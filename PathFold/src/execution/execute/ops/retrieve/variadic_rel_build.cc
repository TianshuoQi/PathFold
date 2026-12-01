/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include "neug/execution/execute/ops/retrieve/variadic_rel_build.h"

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_set>
#include <utility>
#include <vector>

#include "neug/execution/common/columns/internal_edge_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/exception/exception.h"
#include "unique_parent_lookup.h"

namespace neug::execution::ops {
namespace {

using detail::LabeledVertex;

struct LabelRange {
  label_t label;
  uint64_t begin;
  uint64_t end;
};

bool contains_label(const std::unordered_set<label_t>& labels, label_t label) {
  return labels.find(label) != labels.end();
}

bool is_endpoint_projection(const physical::Project_ExprAlias& mapping,
                            int input_alias, int& output_alias,
                            std::optional<std::string>& property_name) {
  if (!mapping.has_alias() || !mapping.has_expr() ||
      mapping.expr().operators_size() != 1) {
    return false;
  }
  const auto& op = mapping.expr().operators(0);
  if (!op.has_var() || !op.var().has_tag() ||
      op.var().tag().id() != input_alias) {
    return false;
  }
  if (op.var().has_property() &&
      op.var().property().item_case() != common::Property::kKey) {
    return false;
  }
  output_alias = mapping.alias().value();
  // input_alias is the scan/getV endpoint, so a bare variable carries its
  // typed graph identity. Rel-group FILL keeps that identity through DISTINCT
  // to distinguish equal numeric primary keys from different vertex labels.
  // Scalar projections still require the exact primary-key name below.
  property_name = op.var().has_property()
      ? std::optional<std::string>(op.var().property().key().name())
      : std::nullopt;
  return true;
}

bool is_endpoint_mapping(const physical::PropertyMapping& mapping,
                         int output_alias) {
  if (!mapping.has_data() || mapping.data().operators_size() != 1) {
    return false;
  }
  const auto& op = mapping.data().operators(0);
  return op.has_var() && op.var().has_tag() && !op.var().has_property() &&
         op.var().tag().id() == output_alias;
}

bool is_property_free_edge(const Schema& schema,
                           const physical::BatchInsertEdge& load_edge) {
  if (!load_edge.has_edge_type()) {
    return false;
  }
  const auto& edge_type = load_edge.edge_type();
  label_t edge_label;
  label_t source_label;
  label_t destination_label;
  if (edge_type.type_name().item_case() == common::NameOrId::kId) {
    edge_label = edge_type.type_name().id();
  } else if (edge_type.type_name().item_case() == common::NameOrId::kName) {
    edge_label = schema.get_edge_label_id(edge_type.type_name().name());
  } else {
    return false;
  }
  if (edge_type.src_type_name().item_case() == common::NameOrId::kId) {
    source_label = edge_type.src_type_name().id();
  } else if (edge_type.src_type_name().item_case() ==
             common::NameOrId::kName) {
    source_label =
        schema.get_vertex_label_id(edge_type.src_type_name().name());
  } else {
    return false;
  }
  if (edge_type.dst_type_name().item_case() == common::NameOrId::kId) {
    destination_label = edge_type.dst_type_name().id();
  } else if (edge_type.dst_type_name().item_case() ==
             common::NameOrId::kName) {
    destination_label =
        schema.get_vertex_label_id(edge_type.dst_type_name().name());
  } else {
    return false;
  }
  return schema
      .get_edge_properties_id(source_label, destination_label, edge_label)
      .empty();
}

Direction reverse_direction(Direction direction) {
  return direction == Direction::kOut ? Direction::kIn : Direction::kOut;
}

bool same_primary_key_type(const Schema& schema,
                           const std::vector<label_t>& labels,
                           DataType& type) {
  if (labels.empty()) {
    return false;
  }
  const auto& first_keys = schema.get_vertex_primary_key(labels.front());
  if (first_keys.size() != 1) {
    return false;
  }
  type = std::get<0>(first_keys[0]);
  for (auto label : labels) {
    const auto& keys = schema.get_vertex_primary_key(label);
    if (keys.size() != 1 || std::get<0>(keys[0]) != type) {
      return false;
    }
  }
  return true;
}

class VariadicRelBuildOpr : public IOperator {
 public:
  VariadicRelBuildOpr(std::vector<label_t> source_labels,
                      std::vector<label_t> destination_labels,
                      std::vector<LabelTriplet> recursive_labels,
                      Direction direction, uint32_t lower_bound,
                      uint32_t upper_bound, int source_alias,
                      int destination_alias)
      : source_labels_(std::move(source_labels)),
        destination_labels_(destination_labels.begin(),
                            destination_labels.end()),
        recursive_labels_(std::move(recursive_labels)),
        direction_(direction),
        lower_bound_(lower_bound),
        upper_bound_(upper_bound),
        source_alias_(source_alias),
        destination_alias_(destination_alias) {}

  std::string get_operator_name() const override {
    return "BuildVariadicRelIndexOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    int32_t requested_threads = 1;
    auto thread_it = params.find(kInternalNumThreadsParam);
    if (thread_it != params.end()) {
      requested_threads = thread_it->second.GetValue<int32_t>();
    }

    std::vector<LabelRange> ranges;
    std::unordered_map<label_t, size_t> vertex_counts;
    uint64_t total_slots = 0;
    for (auto label : source_labels_) {
      auto vertices = graph.GetVertexSet(label);
      ranges.push_back({label, total_slots, total_slots + vertices.size()});
      vertex_counts.emplace(label, vertices.size());
      total_slots += vertices.size();
    }
    for (auto label : destination_labels_) {
      if (vertex_counts.find(label) == vertex_counts.end()) {
        vertex_counts.emplace(label, graph.GetVertexSet(label).size());
      }
    }
    auto worker_count =
        static_cast<size_t>(std::max<int32_t>(1, requested_threads));
    worker_count =
        std::min<size_t>(worker_count, std::max<uint64_t>(1, total_slots));

    std::vector<InternalEdgePartitionedData> worker_results;
    worker_results.reserve(worker_count);
    for (size_t worker = 0; worker < worker_count; ++worker) {
      worker_results.emplace_back(vertex_counts);
    }
    std::atomic<bool> failed{false};
    std::mutex error_mutex;
    std::string first_error;
    std::vector<std::thread> workers;
    workers.reserve(worker_count);

    for (size_t worker = 0; worker < worker_count; ++worker) {
      const uint64_t worker_begin = total_slots * worker / worker_count;
      const uint64_t worker_end = total_slots * (worker + 1) / worker_count;
      workers.emplace_back([&, worker, worker_begin, worker_end]() {
        try {
          auto& output = worker_results[worker];
          for (const auto& range : ranges) {
            const uint64_t begin = std::max(worker_begin, range.begin);
            const uint64_t end = std::min(worker_end, range.end);
            for (uint64_t global = begin; global < end && !failed.load();
                 ++global) {
              const vid_t source_vid = global - range.begin;
              if (!graph.IsValidVertex(range.label, source_vid)) {
                continue;
              }
              const LabeledVertex source{range.label, source_vid};
              // DISTINCT endpoints and a zero lower bound permit shortest
              // reachability: each vertex is expanded once, even with cycles,
              // multiple parents or parallel physical relationships.
              std::vector<std::pair<LabeledVertex, uint32_t>> pending{
                  {source, 0}};
              std::unordered_set<LabeledVertex, detail::LabeledVertexHash> seen{
                  source};
              for (size_t head = 0; head < pending.size(); ++head) {
                const auto [current, depth] = pending[head];
                if (depth >= upper_bound_)
                  continue;
                if (contains_label(destination_labels_, current.label))
                  output.add({source.label, source.vid},
                             {current.label, current.vid});
                if (depth + 1 >= upper_bound_)
                  continue;
                auto accept = [&](label_t label, vid_t vid) {
                  LabeledVertex next{label, vid};
                  if (graph.IsValidVertex(label, vid) &&
                      seen.insert(next).second)
                    pending.emplace_back(next, depth + 1);
                };
                for (const auto& edge : recursive_labels_) {
                  if (direction_ == Direction::kOut &&
                      edge.src_label == current.label) {
                    auto edges =
                        graph
                            .GetGenericOutgoingGraphView(
                                edge.src_label, edge.dst_label, edge.edge_label)
                            .get_edges(current.vid);
                    for (auto it = edges.begin(); it != edges.end(); ++it)
                      accept(edge.dst_label, it.get_vertex());
                  }
                  if (direction_ == Direction::kIn &&
                      edge.dst_label == current.label) {
                    auto edges =
                        graph
                            .GetGenericIncomingGraphView(
                                edge.dst_label, edge.src_label, edge.edge_label)
                            .get_edges(current.vid);
                    for (auto it = edges.begin(); it != edges.end(); ++it)
                      accept(edge.src_label, it.get_vertex());
                  }
                }
              }
            }
          }
        } catch (const std::exception& exception) {
          failed.store(true);
          std::lock_guard<std::mutex> guard(error_mutex);
          if (first_error.empty()) {
            first_error = exception.what();
          }
        }
      });
    }
    for (auto& worker : workers) {
      worker.join();
    }
    if (failed.load()) {
      RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT, first_error));
    }

    auto partitioned_data =
        std::make_shared<InternalEdgePartitionedData>(vertex_counts);
    constexpr size_t kMaxDegreeChunks = 2;
    const size_t degree_chunk_count =
        std::min(worker_count, kMaxDegreeChunks);
    for (size_t worker = 0; worker < worker_results.size(); ++worker) {
      const size_t degree_chunk_group =
          worker * degree_chunk_count / worker_count;
      partitioned_data->append_from(std::move(worker_results[worker]),
                                    degree_chunk_group);
    }
    partitioned_data->build_degree_chunks(degree_chunk_count);

    Context result;
    result.set(source_alias_, std::make_shared<InternalEdgeEndpointColumn>(
                                  partitioned_data, true));
    result.set(destination_alias_,
               std::make_shared<InternalEdgeEndpointColumn>(partitioned_data,
                                                            false));
    return result;
  }

 private:
  std::vector<label_t> source_labels_;
  std::unordered_set<label_t> destination_labels_;
  std::vector<LabelTriplet> recursive_labels_;
  Direction direction_;
  uint32_t lower_bound_;
  uint32_t upper_bound_;
  int source_alias_;
  int destination_alias_;
};

}  // namespace

neug::result<OpBuildResultT> VariadicRelBuildOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  if (op_idx + 5 >= plan.plan_size() ||
      !plan.plan(op_idx + 5).opr().has_load_edge()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& path = plan.plan(op_idx + 1).opr().path();
  const auto& vertex = plan.plan(op_idx + 2).opr().vertex();
  const auto& project = plan.plan(op_idx + 3).opr().project();
  const auto& dedup = plan.plan(op_idx + 4).opr().dedup();

  if (op_idx != 0 || !scan.has_alias() || scan.has_idx_predicate() ||
      scan.params().has_predicate() || path.hop_range().lower() != 0 ||
      path.hop_range().upper() <= 0 || !path.has_start_tag() ||
      path.start_tag().value() != scan.alias().value() ||
      (vertex.has_tag() && vertex.tag().value() !=
          (path.has_alias() ? path.alias().value() : -1)) ||
      vertex.opt() != physical::GetV_VOpt_END ||
      path.path_opt() != physical::PathExpand_PathOpt_ARBITRARY ||
      path.is_optional() || path.base().edge_expand().is_optional() ||
      path.base().edge_expand().params().has_predicate() ||
      path.base().get_v().params().has_predicate() || !vertex.has_alias() ||
      vertex.params().has_predicate() || project.is_append() ||
      project.mappings_size() != 2 || dedup.keys_size() != 2) {
    return std::make_pair(nullptr, ContextMeta());
  }
  auto physical_direction =
      parse_direction(path.base().edge_expand().direction());
  if (physical_direction == Direction::kBoth) {
    return std::make_pair(nullptr, ContextMeta());
  }

  auto scan_labels = parse_tables(scan.params());
  auto vertex_labels = parse_tables(vertex.params());
  auto recursive_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  if (scan_labels.empty() || vertex_labels.empty() ||
      recursive_labels.empty()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int source_output_alias = -1;
  int destination_output_alias = -1;
  std::optional<std::string> source_property;
  std::optional<std::string> destination_property;
  bool source_is_scan = is_endpoint_projection(
      project.mappings(0), scan.alias().value(), source_output_alias,
      source_property);
  bool source_is_vertex = is_endpoint_projection(
      project.mappings(0), vertex.alias().value(), source_output_alias,
      source_property);
  bool destination_is_scan = is_endpoint_projection(
      project.mappings(1), scan.alias().value(), destination_output_alias,
      destination_property);
  bool destination_is_vertex = is_endpoint_projection(
      project.mappings(1), vertex.alias().value(), destination_output_alias,
      destination_property);
  if (!((source_is_scan && destination_is_vertex) ||
        (source_is_vertex && destination_is_scan))) {
    return std::make_pair(nullptr, ContextMeta());
  }

  std::vector<label_t> source_labels;
  std::vector<label_t> destination_labels;
  Direction traversal_direction;
  if (source_is_scan) {
    source_labels = std::move(scan_labels);
    destination_labels = std::move(vertex_labels);
    traversal_direction = physical_direction;
  } else {
    source_labels = std::move(vertex_labels);
    destination_labels = std::move(scan_labels);
    traversal_direction = reverse_direction(physical_direction);
  }
  for (auto label : source_labels) {
    if (source_property &&
        schema.get_vertex_primary_key_name(label) != *source_property) {
      return std::make_pair(nullptr, ContextMeta());
    }
  }
  for (auto label : destination_labels) {
    if (destination_property &&
        schema.get_vertex_primary_key_name(label) != *destination_property) {
      return std::make_pair(nullptr, ContextMeta());
    }
  }
  std::unordered_set<int> dedup_aliases;
  for (const auto& key : dedup.keys()) {
    if (!key.has_tag() || key.has_property()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    dedup_aliases.insert(key.tag().id());
  }
  if (dedup_aliases !=
      std::unordered_set<int>{source_output_alias, destination_output_alias}) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& load_edge = plan.plan(op_idx + 5).opr().load_edge();
  if (load_edge.is_create_index() || load_edge.property_mappings_size() != 2 ||
      !is_property_free_edge(schema, load_edge) ||
      !is_endpoint_mapping(load_edge.property_mappings(0),
                           source_output_alias) ||
      !is_endpoint_mapping(load_edge.property_mappings(1),
                           destination_output_alias)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  DataType source_type;
  DataType destination_type;
  if (!same_primary_key_type(schema, source_labels, source_type) ||
      !same_primary_key_type(schema, destination_labels, destination_type)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  ContextMeta meta;
  meta.set(source_output_alias, DataType(DataTypeId::kVertex));
  meta.set(destination_output_alias, DataType(DataTypeId::kVertex));
  VLOG(1) << "Verified DISTINCT endpoint reachability build";
  auto opr = std::make_unique<VariadicRelBuildOpr>(
      std::move(source_labels), std::move(destination_labels),
      std::move(recursive_labels), traversal_direction,
      path.hop_range().lower(), path.hop_range().upper(), source_output_alias,
      destination_output_alias);
  return std::make_pair(std::move(opr), std::move(meta));
}

}  // namespace neug::execution::ops
