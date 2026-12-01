/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include "neug/execution/execute/ops/retrieve/fill_root_post_lookup.h"
#include "neug/execution/utils/fill_source_proof.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <exception>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include <glog/logging.h>

#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/get_v.h"
#include "neug/execution/common/operators/retrieve/path_expand.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/common/types/value.h"
#include "neug/execution/expression/expr.h"
#include "neug/execution/expression/predicates.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/graph/schema.h"
#include "unique_parent_lookup.h"

namespace neug::execution::ops {
namespace {

using detail::FindUniqueParent;
using detail::LabeledVertex;
using detail::LabeledVertexHash;
using detail::UniqueParentStatus;

enum class TreeViolation { kNone, kMultipleParents, kCycle };

struct RootResolution {
  bool found = false;
  LabeledVertex root{};
  size_t depth = 0;
};

struct RootMatch {
  vid_t root_vid;
  size_t input_index;
};

bool is_fill_root_lookup_enabled(const ParamsMap& params) {
  auto it = params.find(kInternalEnableFillRootLookupParam);
  return it != params.end() && it->second.GetValue<bool>();
}

int32_t get_thread_count(const ParamsMap& params) {
  auto it = params.find(kInternalNumThreadsParam);
  return it == params.end() ? 1 : std::max(1, it->second.GetValue<int32_t>());
}

bool set_violation(std::atomic<TreeViolation>& violation,
                   TreeViolation value) {
  TreeViolation expected = TreeViolation::kNone;
  return violation.compare_exchange_strong(expected, value);
}

RootResolution resolve_root(
    const StorageReadInterface& graph, const LabeledVertex& source,
    const std::vector<LabelTriplet>& recursive_labels, label_t post_label,
    std::unordered_map<LabeledVertex, RootResolution, LabeledVertexHash>& cache,
    std::atomic<TreeViolation>& violation, std::atomic<bool>& stop) {
  auto cached = cache.find(source);
  if (cached != cache.end()) {
    return cached->second;
  }

  std::vector<LabeledVertex> chain;
  chain.reserve(16);
  LabeledVertex current = source;
  RootResolution base;

  while (!stop.load(std::memory_order_relaxed)) {
    cached = cache.find(current);
    if (cached != cache.end()) {
      base = cached->second;
      break;
    }
    if (current.label == post_label) {
      base = RootResolution{true, current, 0};
      cache.emplace(current, base);
      break;
    }
    if (std::find(chain.begin(), chain.end(), current) != chain.end()) {
      set_violation(violation, TreeViolation::kCycle);
      stop.store(true, std::memory_order_relaxed);
      return {};
    }
    chain.push_back(current);

    auto parent =
        FindUniqueParent(graph, current, recursive_labels, Direction::kOut);
    if (parent.status == UniqueParentStatus::kMultiple) {
      set_violation(violation, TreeViolation::kMultipleParents);
      stop.store(true, std::memory_order_relaxed);
      return {};
    }
    if (parent.status == UniqueParentStatus::kNone) {
      base = RootResolution{};
      break;
    }
    current = parent.parent;
  }

  if (stop.load(std::memory_order_relaxed)) {
    return {};
  }
  for (auto it = chain.rbegin(); it != chain.rend(); ++it) {
    if (base.found) {
      ++base.depth;
    }
    cache.insert_or_assign(*it, base);
  }
  auto result = cache.find(source);
  return result == cache.end() ? base : result->second;
}

class FillRootPostLookupOpr : public IOperator {
 public:
  FillRootPostLookupOpr(PathExpandParams path_params, GetVParams get_v_params,
                        label_t post_label,
                        std::unique_ptr<ExprBase>&& vertex_predicate)
      : path_params_(std::move(path_params)),
        get_v_params_(std::move(get_v_params)),
        post_label_(post_label),
        vertex_predicate_(std::move(vertex_predicate)) {}

  std::string get_operator_name() const override {
    return "FillRootPostLookupOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&& ctx,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    if (!is_fill_root_lookup_enabled(params)) {
      return eval_generic(graph_interface, graph, params, std::move(ctx));
    }

    Context fallback_ctx = ctx;
    auto input_column =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(path_params_.start_tag));
    if (!input_column) {
      return eval_generic(graph_interface, graph, params,
                          std::move(fallback_ctx));
    }

    std::vector<LabeledVertex> inputs;
    inputs.reserve(input_column->size());
    foreach_vertex(*input_column,
                   [&](size_t, label_t label, vid_t vid) {
                     inputs.push_back({label, vid});
                   });

    const size_t worker_count = std::min<size_t>(
        std::max<size_t>(1, get_thread_count(params)),
        std::max<size_t>(1, inputs.size()));
    const bool has_vertex_predicate = vertex_predicate_ != nullptr;
    std::vector<std::unique_ptr<BindedExprBase>> worker_predicates;
    if (has_vertex_predicate) {
      worker_predicates.reserve(worker_count);
      for (size_t worker = 0; worker < worker_count; ++worker) {
        worker_predicates.emplace_back(
            vertex_predicate_->bind(&graph_interface, params));
      }
    }
    std::vector<std::vector<std::vector<RootMatch>>> worker_results(
        worker_count);
    std::vector<std::thread> workers;
    workers.reserve(worker_count);
    std::atomic<TreeViolation> violation{TreeViolation::kNone};
    std::atomic<bool> stop{false};
    std::mutex exception_mutex;
    std::exception_ptr first_exception;

    auto join_workers = [&]() {
      for (auto& worker : workers) {
        if (worker.joinable()) {
          worker.join();
        }
      }
    };

    try {
      for (size_t worker = 0; worker < worker_count; ++worker) {
        const size_t begin = inputs.size() * worker / worker_count;
        const size_t end = inputs.size() * (worker + 1) / worker_count;
        workers.emplace_back([&, worker, begin, end]() {
          try {
            std::unordered_map<LabeledVertex, RootResolution,
                               LabeledVertexHash>
                cache;
            cache.reserve(end - begin);
            std::unordered_map<vid_t, bool> predicate_cache;
            if (has_vertex_predicate) {
              predicate_cache.reserve(end - begin);
            }
            auto& by_depth = worker_results[worker];
            for (size_t index = begin;
                 index < end && !stop.load(std::memory_order_relaxed);
                 ++index) {
              auto root = resolve_root(graph, inputs[index], path_params_.labels,
                                       post_label_, cache, violation, stop);
              if (!root.found || root.depth < path_params_.hop_lower ||
                  root.depth >= path_params_.hop_upper) {
                continue;
              }
              if (has_vertex_predicate) {
                auto predicate_it = predicate_cache.find(root.root.vid);
                if (predicate_it == predicate_cache.end()) {
                  const bool accepted =
                      worker_predicates[worker]
                          ->Cast<VertexExprBase>()
                          .eval_vertex(post_label_, root.root.vid)
                          .IsTrue();
                  predicate_it =
                      predicate_cache.emplace(root.root.vid, accepted).first;
                }
                if (!predicate_it->second) {
                  continue;
                }
              }
              if (by_depth.size() <= root.depth) {
                by_depth.resize(root.depth + 1);
              }
              by_depth[root.depth].push_back({root.root.vid, index});
            }
          } catch (...) {
            stop.store(true, std::memory_order_relaxed);
            std::lock_guard<std::mutex> guard(exception_mutex);
            if (!first_exception) {
              first_exception = std::current_exception();
            }
          }
        });
      }
    } catch (...) {
      stop.store(true, std::memory_order_relaxed);
      join_workers();
      throw;
    }
    join_workers();
    if (first_exception) {
      std::rethrow_exception(first_exception);
    }

    const auto tree_violation = violation.load();
    if (tree_violation != TreeViolation::kNone) {
      LOG(WARNING) << "FILL REPLYOF root lookup fell back to generic path "
                      "expansion: "
                   << (tree_violation == TreeViolation::kMultipleParents
                           ? "multiple parents"
                           : "cycle");
      return eval_generic(graph_interface, graph, params,
                          std::move(fallback_ctx));
    }

    size_t max_depth = 0;
    size_t result_size = 0;
    for (const auto& by_depth : worker_results) {
      max_depth = std::max(max_depth, by_depth.size());
      for (const auto& matches : by_depth) {
        result_size += matches.size();
      }
    }

    MLVertexColumnBuilderOpt builder(std::set<label_t>{post_label_});
    builder.reserve(result_size);
    std::vector<size_t> offsets;
    offsets.reserve(result_size);
    for (size_t depth = 0; depth < max_depth; ++depth) {
      for (const auto& by_depth : worker_results) {
        if (depth >= by_depth.size()) {
          continue;
        }
        for (const auto& match : by_depth[depth]) {
          builder.push_back_opt({post_label_, match.root_vid});
          offsets.push_back(match.input_index);
        }
      }
    }
    ctx.set_with_reshuffle(get_v_params_.alias, builder.finish(), offsets);
    return ctx;
  }

 private:
  neug::result<Context> eval_generic(IStorageInterface& graph_interface,
                                     const StorageReadInterface& graph,
                                     const ParamsMap& params,
                                     Context&& ctx) const {
    auto expanded =
        PathExpand::edge_expand_p(graph, std::move(ctx), path_params_);
    if (!expanded) {
      RETURN_ERROR(expanded.error());
    }
    if (vertex_predicate_) {
      auto expression = vertex_predicate_->bind(&graph_interface, params);
      GeneralPred predicate(std::move(expression));
      return GetV::get_vertex_from_edges(graph_interface,
                                         std::move(expanded.value()),
                                         get_v_params_, predicate);
    }
    return GetV::get_vertex_from_edges(
        graph_interface, std::move(expanded.value()), get_v_params_,
        DummyPred());
  }

  PathExpandParams path_params_;
  GetVParams get_v_params_;
  label_t post_label_;
  std::unique_ptr<ExprBase> vertex_predicate_;
};

uint64_t bi4_pair_key(vid_t forum, vid_t person) {
  return (static_cast<uint64_t>(forum) << 32) |
         static_cast<uint64_t>(person);
}

class Bi4MessageCountAggregateOpr : public IOperator {
 public:
  Bi4MessageCountAggregateOpr(int forum_alias, int person_alias,
                              int count_alias, uint32_t upper_bound,
                              int presence_alias)
      : forum_alias_(forum_alias),
        person_alias_(person_alias),
        count_alias_(count_alias),
        presence_alias_(presence_alias),
        upper_bound_(upper_bound) {}

  std::string get_operator_name() const override {
    return "Bi4MessageCountAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    const auto& schema = graph.schema();
    const auto forum_label = schema.get_vertex_label_id("FORUM");
    const auto person_label = schema.get_vertex_label_id("PERSON");
    const auto comment_label = schema.get_vertex_label_id("COMMENT");
    const auto post_label = schema.get_vertex_label_id("POST");
    const auto container_label = schema.get_edge_label_id("CONTAINEROF");
    const auto creator_label = schema.get_edge_label_id("HASCREATOR");
    const auto reply_label = schema.get_edge_label_id("REPLYOF");

    const auto containing_forums = graph.GetGenericIncomingGraphView(
        post_label, forum_label, container_label);
    const auto comment_creators = graph.GetGenericOutgoingGraphView(
        comment_label, person_label, creator_label);
    const auto post_creators = graph.GetGenericOutgoingGraphView(
        post_label, person_label, creator_label);
    const auto comments = graph.GetVertexSet(comment_label);
    const auto posts = graph.GetVertexSet(post_label);
    const std::vector<LabelTriplet> recursive_labels{
        {comment_label, comment_label, reply_label},
        {comment_label, post_label, reply_label}};

    const size_t input_size = comments.size() + posts.size();
    const size_t worker_count = std::min<size_t>(
        std::max<int32_t>(1, get_thread_count(params)),
        std::max<size_t>(1, input_size));
    std::vector<std::unordered_map<uint64_t, int64_t>> worker_counts(
        worker_count);
    std::vector<std::thread> workers;
    workers.reserve(worker_count);
    std::atomic<bool> stop{false};
    std::mutex exception_mutex;
    std::exception_ptr first_exception;

    auto join_workers = [&]() {
      for (auto& worker : workers) {
        if (worker.joinable()) {
          worker.join();
        }
      }
    };
    try {
      for (size_t worker = 0; worker < worker_count; ++worker) {
        const size_t begin = input_size * worker / worker_count;
        const size_t end = input_size * (worker + 1) / worker_count;
        workers.emplace_back([&, worker, begin, end]() {
          try {
            auto& counts = worker_counts[worker];
            counts.reserve((end - begin) / 4 + 1);
            std::vector<vid_t> forums;
            std::vector<vid_t> creators;
            forums.reserve(2);
            creators.reserve(2);

            for (size_t index = begin;
                 index < end && !stop.load(std::memory_order_relaxed);
                 ++index) {
              const bool is_comment = index < comments.size();
              const auto message_label =
                  is_comment ? comment_label : post_label;
              const auto message = static_cast<vid_t>(
                  is_comment ? index : index - comments.size());
              if (!graph.IsValidVertex(message_label, message)) {
                continue;
              }

              forums.clear();
              const LabeledVertex source{message_label, message};
              std::vector<std::pair<LabeledVertex, uint32_t>> pending{
                  {source, 0}};
              std::unordered_set<LabeledVertex, LabeledVertexHash> seen{source};
              for (size_t head = 0; head < pending.size(); ++head) {
                const auto [current, depth] = pending[head];
                if (depth >= upper_bound_)
                  continue;
                if (current.label == post_label) {
                  auto parents = containing_forums.get_edges(current.vid);
                  for (auto edge = parents.begin(); edge != parents.end();
                       ++edge)
                    if (std::find(forums.begin(), forums.end(),
                                  edge.get_vertex()) == forums.end())
                      forums.push_back(edge.get_vertex());
                }
                if (depth + 1 >= upper_bound_ || current.label != comment_label)
                  continue;
                for (const auto& labels : recursive_labels) {
                  auto parents = graph
                                     .GetGenericOutgoingGraphView(
                                         labels.src_label, labels.dst_label,
                                         labels.edge_label)
                                     .get_edges(current.vid);
                  for (auto edge = parents.begin(); edge != parents.end();
                       ++edge) {
                    LabeledVertex next{labels.dst_label, edge.get_vertex()};
                    if (seen.insert(next).second)
                      pending.emplace_back(next, depth + 1);
                  }
                }
              }
              if (forums.empty()) {
                continue;
              }

              creators.clear();
              auto creator_edges = is_comment
                                       ? comment_creators.get_edges(message)
                                       : post_creators.get_edges(message);
              for (auto edge = creator_edges.begin();
                   edge != creator_edges.end(); ++edge) {
                const auto creator = edge.get_vertex();
                if (std::find(creators.begin(), creators.end(), creator) ==
                    creators.end()) {
                  creators.push_back(creator);
                }
              }
              for (const auto forum : forums) {
                for (const auto creator : creators) {
                  ++counts[bi4_pair_key(forum, creator)];
                }
              }
            }
          } catch (...) {
            stop.store(true, std::memory_order_relaxed);
            std::lock_guard<std::mutex> guard(exception_mutex);
            if (!first_exception) {
              first_exception = std::current_exception();
            }
          }
        });
      }
    } catch (...) {
      stop.store(true, std::memory_order_relaxed);
      join_workers();
      throw;
    }
    join_workers();
    if (first_exception) {
      std::rethrow_exception(first_exception);
    }

    std::unordered_map<uint64_t, int64_t> counts;
    size_t pair_count = 0;
    for (const auto& local : worker_counts) {
      pair_count += local.size();
    }
    counts.reserve(pair_count);
    for (const auto& local : worker_counts) {
      for (const auto& [key, count] : local) {
        counts[key] += count;
      }
    }
    std::vector<std::pair<uint64_t, int64_t>> rows(counts.begin(),
                                                    counts.end());
    std::sort(rows.begin(), rows.end(),
              [](const auto& lhs, const auto& rhs) {
                return lhs.first < rhs.first;
              });

    ValueColumnBuilder<int64_t> forum_builder;
    ValueColumnBuilder<int64_t> person_builder;
    ValueColumnBuilder<int64_t> count_builder;
    forum_builder.reserve(rows.size());
    person_builder.reserve(rows.size());
    count_builder.reserve(rows.size());
    for (const auto& [key, count] : rows) {
      const auto forum = static_cast<vid_t>(key >> 32);
      const auto person = static_cast<vid_t>(key & 0xffffffffULL);
      forum_builder.push_back_opt(
          graph.GetVertexId(forum_label, forum).as_int64());
      person_builder.push_back_opt(
          graph.GetVertexId(person_label, person).as_int64());
      count_builder.push_back_opt(count);
    }

    Context result;
    result.set(forum_alias_, forum_builder.finish());
    result.set(person_alias_, person_builder.finish());
    result.set(count_alias_, count_builder.finish());
    if (presence_alias_ >= 0) {
      ValueColumnBuilder<int64_t> presence;
      for (size_t i = 0; i < rows.size(); ++i)
        presence.push_back_opt(1);
      result.set(presence_alias_, presence.finish());
    }
    return result;
  }

 private:
  int forum_alias_;
  int person_alias_;
  int count_alias_;
  int presence_alias_;
  uint32_t upper_bound_;
};

bool same_label_tables(const algebra::QueryParams& params,
                       std::vector<label_t> expected) {
  auto actual = parse_tables(params);
  std::sort(actual.begin(), actual.end());
  std::sort(expected.begin(), expected.end());
  return actual == expected;
}

bool is_replyof_root_shape(const Schema& schema,
                           const std::vector<LabelTriplet>& labels,
                           label_t comment_label, label_t post_label,
                           label_t replyof_label) {
  bool reaches_post = false;
  if (labels.empty()) {
    return false;
  }
  for (const auto& label : labels) {
    if (label.edge_label != replyof_label ||
        label.src_label != comment_label ||
        (label.dst_label != comment_label && label.dst_label != post_label)) {
      return false;
    }
    reaches_post = reaches_post || label.dst_label == post_label;
  }
  return reaches_post && schema.get_edge_label_name(replyof_label) == "REPLYOF";
}

}  // namespace

neug::result<OpBuildResultT> FillRootPostLookupOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& path = plan.plan(op_idx).opr().path();
  const auto& vertex = plan.plan(op_idx + 1).opr().vertex();
  if (!path.has_base() || !path.base().has_edge_expand() ||
      !path.base().has_get_v() || !vertex.has_params() ||
      path.path_opt() != physical::PathExpand_PathOpt_ARBITRARY ||
      path.is_optional() || path.base().edge_expand().is_optional() ||
      path.base().edge_expand().params().has_predicate() ||
      path.base().get_v().params().has_predicate() ||
      parse_direction(path.base().edge_expand().direction()) !=
          Direction::kOut ||
      parse_opt(path.base().get_v().opt()) != VOpt::kEnd ||
      parse_opt(vertex.opt()) != VOpt::kEnd || !vertex.has_alias() ||
      (path.has_alias() && path.alias().value() != -1) ||
      (vertex.has_tag() && vertex.tag().value() != -1)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  if (!schema.contains_vertex_label("COMMENT") ||
      !schema.contains_vertex_label("POST") ||
      !schema.contains_edge_label("REPLYOF")) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto comment_label = schema.get_vertex_label_id("COMMENT");
  const auto post_label = schema.get_vertex_label_id("POST");
  const auto replyof_label = schema.get_edge_label_id("REPLYOF");
  auto recursive_labels =
      parse_label_triplets(plan.plan(op_idx).meta_data(0));
  if (!is_replyof_root_shape(schema, recursive_labels, comment_label,
                             post_label, replyof_label)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  auto edge_tables = parse_tables(path.base().edge_expand().params());
  auto base_vertex_tables = parse_tables(path.base().get_v().params());
  auto vertex_tables = parse_tables(vertex.params());
  if (edge_tables != std::vector<label_t>{replyof_label} ||
      base_vertex_tables != std::vector<label_t>{post_label} ||
      vertex_tables != std::vector<label_t>{post_label}) {
    return std::make_pair(nullptr, ContextMeta());
  }

  if (path.base().edge_expand().expand_opt() !=
      physical::EdgeExpand_ExpandOpt_EDGE) {
    return std::make_pair(nullptr, ContextMeta());
  }

  PathExpandParams path_params;
  path_params.start_tag =
      path.has_start_tag() ? path.start_tag().value() : -1;
  path_params.labels = std::move(recursive_labels);
  path_params.alias = path.has_alias() ? path.alias().value() : -1;
  path_params.dir = Direction::kOut;
  path_params.hop_lower = path.hop_range().lower();
  path_params.hop_upper = path.hop_range().upper();
  path_params.opt = PathOpt::kArbitrary;

  GetVParams get_v_params;
  get_v_params.opt = VOpt::kEnd;
  get_v_params.tag = path.has_alias() ? path.alias().value() : -1;
  get_v_params.tables = std::move(vertex_tables);
  get_v_params.alias = vertex.alias().value();

  std::unique_ptr<ExprBase> vertex_predicate;
  if (vertex.params().has_predicate()) {
    vertex_predicate = parse_expression(vertex.params().predicate(), ctx_meta,
                                        VarType::kVertex);
  }

  ContextMeta ret_meta = ctx_meta;
  ret_meta.set(get_v_params.alias, DataType::VERTEX);
  return std::make_pair(std::make_unique<FillRootPostLookupOpr>(
                            std::move(path_params), std::move(get_v_params),
                            post_label, std::move(vertex_predicate)),
                        ret_meta);
}

neug::result<OpBuildResultT> Bi4MessageCountAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  if (op_idx != 0 ||
      !execution::detail::exact_fill_source(
          plan,
          "FILL BI4_MESSAGE_COUNT() FROM (MATCH "
          "(forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..]-(message:"
          "COMMENT:POST)-[:HASCREATOR]->(person:PERSON) RETURN "
          "forum.id,person.id,count(DISTINCT message))"))
    return std::make_pair(nullptr, ContextMeta());
  constexpr int kLoadOffset = 8;
  if (op_idx + kLoadOffset >= plan.plan_size() ||
      !schema.contains_vertex_label("FORUM") ||
      !schema.contains_vertex_label("PERSON") ||
      !schema.contains_vertex_label("COMMENT") ||
      !schema.contains_vertex_label("POST") ||
      !schema.contains_edge_label("CONTAINEROF") ||
      !schema.contains_edge_label("HASCREATOR") ||
      !schema.contains_edge_label("REPLYOF") ||
      !schema.contains_edge_label("BI4_MESSAGE_COUNT")) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto forum_label = schema.get_vertex_label_id("FORUM");
  const auto person_label = schema.get_vertex_label_id("PERSON");
  const auto comment_label = schema.get_vertex_label_id("COMMENT");
  const auto post_label = schema.get_vertex_label_id("POST");
  const auto container_label = schema.get_edge_label_id("CONTAINEROF");
  const auto creator_label = schema.get_edge_label_id("HASCREATOR");
  const auto reply_label = schema.get_edge_label_id("REPLYOF");
  const auto bi4_label = schema.get_edge_label_id("BI4_MESSAGE_COUNT");

  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& container =
      plan.plan(op_idx + (message_first_ ? 3 : 1)).opr().edge();
  const auto& path =
      plan.plan(op_idx + (message_first_ ? 1 : 2)).opr().path();
  const auto& message =
      plan.plan(op_idx + (message_first_ ? 2 : 3)).opr().vertex();
  const auto& creator = plan.plan(op_idx + 4).opr().edge();
  const auto& group = plan.plan(op_idx + 6).opr().group_by();
  const auto& output = plan.plan(op_idx + 7).opr().project();
  const auto& load = plan.plan(op_idx + kLoadOffset).opr().load_edge();

  const auto expected_scan_tables =
      message_first_ ? std::vector<label_t>{comment_label, post_label}
                     : std::vector<label_t>{forum_label};
  const auto expected_vertex_tables =
      message_first_ ? std::vector<label_t>{post_label}
                     : std::vector<label_t>{comment_label, post_label};
  if (!same_label_tables(scan.params(), expected_scan_tables) ||
      parse_tables(container.params()) !=
          std::vector<label_t>{container_label} ||
      parse_direction(container.direction()) !=
          (message_first_ ? Direction::kIn : Direction::kOut) ||
      !path.has_base() || !path.base().has_edge_expand() ||
      parse_tables(path.base().edge_expand().params()) !=
          std::vector<label_t>{reply_label} ||
      parse_direction(path.base().edge_expand().direction()) !=
          (message_first_ ? Direction::kOut : Direction::kIn) ||
      path.hop_range().lower() != 0 ||
      !same_label_tables(message.params(), expected_vertex_tables) ||
      parse_tables(creator.params()) != std::vector<label_t>{creator_label} ||
      parse_direction(creator.direction()) != Direction::kOut ||
      group.mappings_size() != 2 || group.functions_size() != 1 ||
      group.functions(0).aggregate() !=
          physical::GroupBy_AggFunc::COUNT_DISTINCT ||
      (output.mappings_size() != 3 && output.mappings_size() != 4) ||
      load.is_create_index() ||
      load.property_mappings_size() != output.mappings_size() ||
      load.edge_type().type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().src_type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().dst_type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().type_name().id() != bi4_label ||
      load.edge_type().src_type_name().id() != forum_label ||
      load.edge_type().dst_type_name().id() != person_label) {
    return std::make_pair(nullptr, ContextMeta());
  }

  if (std::get<0>(schema.get_vertex_primary_key(forum_label).at(0)).id() !=
          DataTypeId::kInt64 ||
      std::get<0>(schema.get_vertex_primary_key(person_label).at(0)).id() !=
          DataTypeId::kInt64)
    return std::make_pair(nullptr, ContextMeta());
  const auto& forum_pk = schema.get_vertex_primary_key_name(forum_label);
  const auto& person_pk = schema.get_vertex_primary_key_name(person_label);
  const std::array<std::string, 3> expected_properties{
      forum_pk, person_pk, "messageCount"};
  for (int index = 0; index < 3; ++index) {
    const auto& mapping = load.property_mappings(index);
    if (!mapping.has_property() ||
        mapping.property().item_case() != common::Property::kKey ||
        mapping.property().key().name() != expected_properties[index]) {
      return std::make_pair(nullptr, ContextMeta());
    }
  }

  if (output.mappings_size() == 4) {
    const auto& mapping = load.property_mappings(3);
    const auto& value = output.mappings(3).expr();
    if (!mapping.has_property() ||
        mapping.property().item_case() != common::Property::kKey ||
        !mapping.property().key().name().starts_with(
            "__neug_fill_state_n_rows_") ||
        value.operators_size() != 1 || !value.operators(0).has_const_() ||
        value.operators(0).const_().item_case() != common::Value::kI64 ||
        value.operators(0).const_().i64() != 1)
      return std::make_pair(nullptr, ContextMeta());
  }
  std::array<int, 4> aliases{-1, -1, -1, -1};
  for (int index = 0; index < output.mappings_size(); ++index) {
    if (!output.mappings(index).has_alias()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    aliases[index] = output.mappings(index).alias().value();
  }

  ContextMeta meta;
  for (const auto alias : aliases) {
    if (alias >= 0)
      meta.set(alias, DataType::INT64);
  }
  VLOG(1) << "Fused BI4 message-count derived relation aggregation";
  return std::make_pair(std::make_unique<Bi4MessageCountAggregateOpr>(
                            aliases[0], aliases[1], aliases[2],
                            path.hop_range().upper(), aliases[3]),
                        std::move(meta));
}

}  // namespace neug::execution::ops
