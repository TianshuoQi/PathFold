/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include "neug/execution/execute/ops/retrieve/direct_degree_aggregate.h"
#include "neug/execution/utils/fill_source_proof.h"
#include "neug/execution/utils/fill_writeback_recorder.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cstdlib>
#include <cstdint>
#include <memory>
#include <map>
#include <optional>
#include <set>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/group_by.h"
#include "neug/execution/common/operators/retrieve/project.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/execute/ops/retrieve/project_utils.h"
#include "neug/execution/execute/ops/retrieve/project.h"
#include "neug/execution/execute/ops/retrieve/group_by.h"
#include "neug/execution/execute/ops/retrieve/edge.h"
#include "neug/execution/execute/ops/retrieve/intersect.h"
#include "neug/execution/execute/ops/retrieve/select.h"
#include "neug/execution/execute/ops/retrieve/scan.h"
#include "neug/execution/expression/expr.h"
#include "neug/execution/expression/special_predicates.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/graph/graph_interface.h"

namespace neug::execution::ops {
namespace {

constexpr size_t kParallelMinVertices = 32768;
constexpr size_t kParallelMinVerticesPerWorker = 16384;

struct DegreeRow {
  int64_t oid;
  int64_t degree;
};

int alias_value(const google::protobuf::Int32Value& alias) {
  return alias.value();
}

bool is_plain_query_params(const algebra::QueryParams& params) {
  return !params.has_predicate() && !params.has_limit() &&
         params.columns_size() == 0 && !params.is_all_columns() &&
         params.extra().empty() &&
         (params.sample_ratio() == 0.0 || params.sample_ratio() == 1.0);
}

bool parse_property_projection(const physical::Project_ExprAlias& mapping,
                               int& input_alias, int& output_alias,
                               std::string& property_name) {
  if (!mapping.has_alias() || !mapping.has_expr() ||
      mapping.expr().operators_size() != 1) {
    return false;
  }
  const auto& op = mapping.expr().operators(0);
  if (!op.has_var() || !op.var().has_tag() || !op.var().has_property() ||
      op.var().property().item_case() != common::Property::kKey) {
    return false;
  }
  input_alias = op.var().tag().id();
  output_alias = alias_value(mapping.alias());
  property_name = op.var().property().key().name();
  return true;
}

bool parse_variable_projection(const physical::Project_ExprAlias& mapping,
                               int& input_alias, int& output_alias) {
  if (!mapping.has_alias() || !mapping.has_expr() ||
      mapping.expr().operators_size() != 1) {
    return false;
  }
  const auto& op = mapping.expr().operators(0);
  if (!op.has_var() || !op.var().has_tag() || op.var().has_property()) {
    return false;
  }
  input_alias = op.var().tag().id();
  output_alias = alias_value(mapping.alias());
  return true;
}

bool parse_identity_projection(const physical::Project_ExprAlias& mapping,
                               int& alias) {
  int input_alias = -1;
  int output_alias = -1;
  if (!parse_variable_projection(mapping, input_alias, output_alias) ||
      input_alias != output_alias) {
    return false;
  }
  alias = input_alias;
  return true;
}

bool parse_load_mapping(const physical::PropertyMapping& mapping,
                        std::string& property_name, int& input_alias) {
  if (!mapping.has_property() || !mapping.property().has_key() ||
      mapping.data().operators_size() != 1 ||
      !mapping.data().operators(0).has_var() ||
      mapping.data().operators(0).var().has_property()) {
    return false;
  }
  property_name = mapping.property().key().name();
  input_alias = mapping.data().operators(0).var().tag().id();
  return true;
}

bool load_targets_label(const physical::PhysicalPlan& plan, int group_idx,
                        label_t target_label) {
  const int load_idx = group_idx + 2;
  if (load_idx >= plan.plan_size() ||
      !plan.plan(group_idx + 1).opr().has_project() ||
      !plan.plan(load_idx).opr().has_load_vertex()) {
    return false;
  }
  const auto& load = plan.plan(load_idx).opr().load_vertex();
  return load.is_create_index() && load.vertex_type().has_id() &&
         load.vertex_type().id() == target_label;
}

size_t worker_count(const ParamsMap& params, size_t vertex_count) {
  if (vertex_count < kParallelMinVertices) {
    return 1;
  }
  auto enabled = params.find(kInternalEnableFillScanParallelParam);
  auto threads = params.find(kInternalNumThreadsParam);
  if (enabled == params.end() || threads == params.end() ||
      !enabled->second.GetValue<bool>()) {
    return 1;
  }
  const auto requested =
      static_cast<size_t>(std::max(1, threads->second.GetValue<int32_t>()));
  return std::min(requested,
                  std::max<size_t>(
                      1, vertex_count / kParallelMinVerticesPerWorker));
}

size_t query_worker_count(const ParamsMap& params, size_t row_count) {
  if (row_count < 256) {
    return 1;
  }
  auto threads = params.find(kInternalNumThreadsParam);
  if (threads == params.end()) {
    return 1;
  }
  const auto requested =
      static_cast<size_t>(std::max(1, threads->second.GetValue<int32_t>()));
  return std::min(requested, std::max<size_t>(1, row_count / 256));
}

// Avoid allocating one row per neighbor merely to reduce it to one SUM.
// Each visible parallel edge and each input occurrence still contributes.
class ConditionalNeighborSumAggregateOpr : public IOperator {
 public:
  ConditionalNeighborSumAggregateOpr(std::vector<LabelTriplet> labels,
      bool incoming, int input, int other, int weight, int output)
      : labels_(std::move(labels)), incoming_(incoming), input_(input),
        other_(other), weight_(weight), output_(output) {}
  std::string get_operator_name() const override {
    return "ConditionalNeighborSumAggregateOpr";
  }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap&,
                             Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto input = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_));
    const auto other = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(other_));
    const auto values = ctx.get(weight_);
    const auto typed = std::dynamic_pointer_cast<ValueColumn<int64_t>>(values);
    struct Neighbors { label_t label; GenericView view; };
    std::unordered_map<label_t, std::vector<Neighbors>> views;
    for (const auto& label : labels_) {
      const auto source = incoming_ ? label.dst_label : label.src_label;
      const auto neighbor = incoming_ ? label.src_label : label.dst_label;
      views[source].push_back({neighbor,
          incoming_ ? graph.GetGenericIncomingGraphView(source, neighbor, label.edge_label)
                    : graph.GetGenericOutgoingGraphView(source, neighbor, label.edge_label)});
    }
    int64_t sum = 0;
    bool any_row = false, any_value = false;
    foreach_vertex(*input, [&](size_t row, label_t label, vid_t vertex) {
      if (input->is_optional() && !input->has_value(row)) { return; }
      const auto found = views.find(label);
      if (found == views.end()) { return; }
      const bool other_valid = !other->is_optional() || other->has_value(row);
      const auto target = other_valid ? other->get_vertex(row) : VertexRecord();
      const bool weight_valid = values->has_value(row);
      const int64_t weight = !weight_valid ? 0 : typed ? typed->get_value(row)
          : values->get_elem(row).GetValue<int64_t>();
      for (const auto& neighbors : found->second) {
        auto edges = neighbors.view.get_edges(vertex);
        for (auto it = edges.begin(); it != edges.end(); ++it) {
          any_row = true;
          if (!other_valid || (neighbors.label == target.label() &&
                               it.get_vertex() == target.vid())) {
            // NULL inequality takes the zero ELSE branch as well.
            any_value = true;
          } else if (weight_valid) {
            any_value = true;
            sum += weight;
          }
        }
      }
    });
    ValueColumnBuilder<int64_t> builder;
    // Match the existing reducer: empty SUM is zero, all-null SUM is null.
    if (any_row && !any_value) { builder.push_back_null(); }
    else { builder.push_back_opt(sum); }
    Context result;
    result.set(output_, builder.finish());
    return result;
  }
 private:
  std::vector<LabelTriplet> labels_;
  bool incoming_;
  int input_, other_, weight_, output_;
};

// Evaluate each edge weight once per incoming row, before expanding neighbors.
// The guarded weight is never NULL, so a filtered-out row and a zero CASE
// contribution are equivalent under this global integer SUM (including empty).
class FilteredNeighborSumAggregateOpr : public IOperator {
 public:
  FilteredNeighborSumAggregateOpr(std::unique_ptr<IOperator> project,
                                std::unique_ptr<IOperator> aggregate)
      : project_(std::move(project)), aggregate_(std::move(aggregate)) {}
  std::string get_operator_name() const override {
    return "FilteredNeighborSumAggregateOpr";
  }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                             Context&& ctx, OprTimer* timer) override {
    auto weights = project_->Eval(storage, params, std::move(ctx), timer);
    if (!weights) return weights;
    return aggregate_->Eval(storage, params, std::move(weights.value()), timer);
  }
 private:
  std::unique_ptr<IOperator> project_, aggregate_;
};

// A single-label edge traversal followed by a neighbor-keyed integer SUM.
// Keep zero-valued groups and encounter order; do not assume positive counts,
// a particular query, property name, or LIMIT.
class FilteredEdgeSumAggregateOpr : public IOperator {
 public:
  FilteredEdgeSumAggregateOpr(LabelTriplet label, bool incoming, int input,
                             int key, int sum, int value_property,
                             int date_property, SpecialPredicateConfig config)
      : label_(label), incoming_(incoming), input_(input), key_(key), sum_(sum),
        value_property_(value_property), date_property_(date_property),
        config_(std::move(config)) {}

  std::string get_operator_name() const override {
    return "FilteredEdgeSumAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                             Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto input = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_));
    const label_t source = incoming_ ? label_.dst_label : label_.src_label;
    const label_t neighbor = incoming_ ? label_.src_label : label_.dst_label;
    auto view = incoming_ ? graph.GetGenericIncomingGraphView(
                                source, neighbor, label_.edge_label)
                          : graph.GetGenericOutgoingGraphView(
                                source, neighbor, label_.edge_label);
    auto dates = graph.GetEdgeDataAccessor(label_.src_label, label_.dst_label,
                                          label_.edge_label, date_property_);
    auto values = graph.GetEdgeDataAccessor(label_.src_label, label_.dst_label,
                                           label_.edge_label, value_property_);
    phmap::flat_hash_map<vid_t, size_t> positions;
    std::vector<vid_t> keys;
    std::vector<int64_t> sums;
    const auto& bound = config_.comparison_value(params);
    if (!bound.IsNull()) {
      const auto date = bound.GetValue<DateTime>();
      foreach_vertex(*input, [&](size_t row, label_t label, vid_t vertex) {
        // An inner traversal drops null inputs and other input labels.
        if (label != source || (input->is_optional() && !input->has_value(row))) {
          return;
        }
        auto edges = view.get_edges(vertex);
        for (auto it = edges.begin(); it != edges.end(); ++it) {
          if (!(dates.get_typed_data<DateTime>(it) > date)) {
            continue;
          }
          const auto v = it.get_vertex();
          const auto inserted = positions.emplace(v, keys.size());
          if (inserted.second) {
            keys.push_back(v);
            sums.push_back(0);
          }
          // INT64 storage has no per-cell null bitmap. The matcher requires
          // this property on the sole edge label; optional edges are excluded.
          // Thus CASE WHEN property IS NULL THEN 0 ELSE property reads once.
          sums[inserted.first->second] += values.get_typed_data<int64_t>(it);
        }
      });
    }
    MSVertexColumnBuilder key_builder(neighbor);
    ValueColumnBuilder<int64_t> sum_builder;
    sum_builder.reserve(sums.size());
    for (size_t i = 0; i < keys.size(); ++i) {
      key_builder.push_back_opt(keys[i]);
      sum_builder.push_back_opt(sums[i]);
    }
    Context result;
    result.set(key_, key_builder.finish());
    result.set(sum_, sum_builder.finish());
    return result;
  }

 private:
  LabelTriplet label_;
  bool incoming_;
  int input_, key_, sum_, value_property_, date_property_;
  SpecialPredicateConfig config_;
};

bool edge_sum_property(const common::ExprOpr& op, int tag,
                       std::string& property) {
  if (!op.has_var() || !op.var().has_tag() || op.var().tag().id() != tag ||
      !op.var().has_property() || !op.var().property().has_key() ||
      !op.var().property().key().has_name()) {
    return false;
  }
  property = op.var().property().key().name();
  return true;
}

bool edge_sum_zero_case(const common::Expression& expression, int tag,
                        std::string& property) {
  if (expression.operators_size() != 1 ||
      !expression.operators(0).has_case_()) {
    return false;
  }
  const auto& c = expression.operators(0).case_();
  if (c.when_then_expressions_size() != 1) {
    return false;
  }
  const auto& when = c.when_then_expressions(0).when_expression();
  const auto& then = c.when_then_expressions(0).then_result_expression();
  const auto& otherwise = c.else_result_expression();
  std::string when_property;
  // The expression converter may parenthesize the unary IS NULL operand.
  // Accept exactly one property with or without that pair of parentheses.
  const bool parenthesized = when.operators_size() == 4 &&
      when.operators(1).has_brace() &&
      when.operators(1).brace() == common::ExprOpr::LEFT_BRACE &&
      when.operators(3).has_brace() &&
      when.operators(3).brace() == common::ExprOpr::RIGHT_BRACE;
  return (when.operators_size() == 2 || parenthesized) &&
         when.operators(0).has_logical() &&
         when.operators(0).logical() == common::Logical::ISNULL &&
         edge_sum_property(when.operators(parenthesized ? 2 : 1), tag, when_property) &&
         then.operators_size() == 1 && then.operators(0).has_const_() &&
         then.operators(0).const_().item_case() == common::Value::kI64 &&
         then.operators(0).const_().i64() == 0 &&
         otherwise.operators_size() == 1 &&
         edge_sum_property(otherwise.operators(0), tag, property) &&
         property == when_property;
}

// Collapse a pair-keyed property SUM followed by owner-keyed COUNT/SUMs.
// The first property contributes for every input row; the second property
// and the non-null item count contribute once per (owner, item) group.
class VertexPairRollupOpr : public IOperator {
 public:
  VertexPairRollupOpr(int owner, int item, std::string first,
                    std::string second, int key_out, int count_out,
                    int first_out, int second_out)
      : owner_(owner), item_(item), first_(std::move(first)),
        second_(std::move(second)), key_out_(key_out), count_out_(count_out),
        first_out_(first_out), second_out_(second_out) {}
  std::string get_operator_name() const override { return "VertexPairRollupOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap&,
                             Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    auto owners = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(owner_));
    auto items = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(item_));
    using Column = StorageReadInterface::vertex_column_t<int64_t>;
    std::vector<std::shared_ptr<Column>> first(graph.schema().vertex_label_frontier());
    auto second = first;
    for (auto label : items->get_labels_set()) {
      if (!graph.schema().vertex_label_valid(label)) {
        continue;
      }
      const auto names = graph.schema().get_vertex_property_names(label);
      if (std::find(names.begin(), names.end(), first_) != names.end()) {
        first[label] = std::dynamic_pointer_cast<Column>(
            graph.GetVertexPropColumn(label, first_));
      }
      if (std::find(names.begin(), names.end(), second_) != names.end()) {
        second[label] = std::dynamic_pointer_cast<Column>(
            graph.GetVertexPropColumn(label, second_));
      }
    }
    struct Totals { VertexRecord owner; bool null_owner; int64_t count, a, b; };
    phmap::flat_hash_map<int64_t, size_t> positions;
    phmap::flat_hash_set<std::pair<int64_t, int64_t>> pairs;
    std::vector<Totals> totals;
    for (size_t i = 0; i < ctx.row_num(); ++i) {
      const bool owner_null = owners->is_optional() && !owners->has_value(i);
      const bool item_null = items->is_optional() && !items->has_value(i);
      const auto owner = owners->get_vertex(i);
      const auto item = items->get_vertex(i);
      const auto owner_id = owner_null ? -1 : encode_unique_vertex_id(owner.label_, owner.vid_);
      const auto item_id = item_null ? -1 : encode_unique_vertex_id(item.label_, item.vid_);
      const auto slot = positions.emplace(owner_id, totals.size());
      if (slot.second) { totals.push_back({owner, owner_null, 0, 0, 0}); }
      auto& total = totals[slot.first->second];
      if (!item_null && first[item.label_]) {
        total.a += first[item.label_]->get_view(item.vid_);
      }
      if (pairs.emplace(owner_id, item_id).second && !item_null) {
        ++total.count;
        if (second[item.label_]) {
          total.b += second[item.label_]->get_view(item.vid_);
        }
      }
    }
    MLVertexColumnBuilder keys;
    ValueColumnBuilder<int64_t> counts, a, b;
    keys.reserve(totals.size()); counts.reserve(totals.size());
    a.reserve(totals.size()); b.reserve(totals.size());
    for (const auto& row : totals) {
      if (row.null_owner) { keys.push_back_null(); }
      else { keys.push_back_opt(row.owner); }
      counts.push_back_opt(row.count); a.push_back_opt(row.a); b.push_back_opt(row.b);
    }
    Context result;
    result.set(key_out_, keys.finish()); result.set(count_out_, counts.finish());
    result.set(first_out_, a.finish()); result.set(second_out_, b.finish());
    return result;
  }
 private:
  int owner_, item_;
  std::string first_, second_;
  int key_out_, count_out_, first_out_, second_out_;
};

bool rollup_identities(const physical::Project& project, const std::set<int>& expected) {
  if (project.is_append() || project.mappings_size() != static_cast<int>(expected.size())) {
    return false;
  }
  std::set<int> found;
  for (const auto& mapping : project.mappings()) {
    int alias = -1;
    if (!parse_identity_projection(mapping, alias) || !found.insert(alias).second) {
      return false;
    }
  }
  return found == expected;
}

bool local_scalar_vertex_filter(const common::Expression& expr, int alias) {
  if (expr.operators_size() != 3) { return false; }
  const auto& a = expr.operators(0);
  const auto& b = expr.operators(1);
  const auto& c = expr.operators(2);
  return a.has_var() && a.var().has_property() &&
         a.var().property().item_case() == common::Property::kKey &&
         (!a.var().has_tag() || a.var().tag().id() == alias) &&
         b.has_logical() &&
         (b.logical() == common::Logical::EQ || b.logical() == common::Logical::GT ||
          b.logical() == common::Logical::GE || b.logical() == common::Logical::LT ||
          b.logical() == common::Logical::LE || b.logical() == common::Logical::NE) &&
         (c.has_const_() || c.has_param() || c.has_to_datetime());
}

struct DirectedView {
  label_t from, to;
  GenericView edges;
};

DirectedView directed_view(const StorageReadInterface& graph,
                          const LabelTriplet& label, bool incoming) {
  if (incoming) {
    return {label.dst_label, label.src_label,
            graph.GetGenericIncomingGraphView(label.dst_label, label.src_label, label.edge_label)};
  }
  return {label.src_label, label.dst_label,
          graph.GetGenericOutgoingGraphView(label.src_label, label.dst_label, label.edge_label)};
}

// A necessary condition for a row to survive the original intersection is
// that its scanned endpoint reaches a neighbor satisfying the final filter.
// Reverse that one adjacency to seed the scan, then run the original operators.
// Deduplicating only scan identities preserves parallel-edge multiplicity.
class FilteredIntersectSeedOpr : public IOperator {
 public:
  FilteredIntersectSeedOpr(std::vector<LabelTriplet> labels, bool incoming,
      int alias, int neighbor_alias, std::unique_ptr<IOperator> neighbor_scan,
      std::vector<std::unique_ptr<IOperator>> tail)
      : labels_(std::move(labels)), incoming_(incoming), alias_(alias),
        neighbor_alias_(neighbor_alias), neighbor_scan_(std::move(neighbor_scan)), tail_(std::move(tail)) {}
  std::string get_operator_name() const override { return "FilteredIntersectSeedOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                            Context&&, OprTimer* timer) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    auto accepted = neighbor_scan_->Eval(storage, params, Context(), timer);
    if (!accepted) return accepted;
    const auto neighbors = std::dynamic_pointer_cast<IVertexColumn>(accepted.value().get(neighbor_alias_));
    std::vector<DirectedView> reverse;
    for (const auto& label : labels_) {
      reverse.push_back(directed_view(graph, label, !incoming_));
    }
    phmap::flat_hash_set<int64_t> seen;
    MLVertexColumnBuilder seeds;
    for (size_t row = 0; row < neighbors->size(); ++row) {
        const auto neighbor = neighbors->get_vertex(row);
        const auto label = neighbor.label_; const auto v = neighbor.vid_;
        for (const auto& view : reverse) {
          if (view.from != label) continue;
          const auto edges = view.edges.get_edges(v);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            const auto vid = it.get_vertex();
            if (graph.IsValidVertex(view.to, vid) &&
                seen.insert(encode_unique_vertex_id(view.to, vid)).second)
              seeds.push_back_opt(VertexRecord(view.to, vid));
          }
        }
    }
    Context ctx;
    ctx.set(alias_, seeds.finish());
    for (const auto& op : tail_) {
      auto next = op->Eval(storage, params, std::move(ctx), timer);
      if (!next) return next;
      ctx = std::move(next.value());
    }
    return ctx;
  }
 private:
  std::vector<LabelTriplet> labels_;
  bool incoming_;
  int alias_;
  int neighbor_alias_;
  std::unique_ptr<IOperator> neighbor_scan_;
  std::vector<std::unique_ptr<IOperator>> tail_;
};

// Each directed suffix edge belongs to exactly one intermediate vertex.
// Union those vertices per group, then add their visible edge degrees. This
// preserves parallel edges, shared witnesses and duplicate prefix paths without
// materializing a join row for each edge. Caches are local to one execution.
class OptionalSuffixDistinctCountOpr : public IOperator {
 public:
  OptionalSuffixDistinctCountOpr(std::vector<LabelTriplet> first,
      std::vector<LabelTriplet> second, bool first_in, bool second_in,
      int anchor, int key, int key_out, int count_out, std::unique_ptr<ExprBase> filter,
      std::string count_property)
      : first_(std::move(first)), second_(std::move(second)), first_in_(first_in),
        second_in_(second_in), anchor_(anchor), key_(key), key_out_(key_out),
        count_out_(count_out), filter_(std::move(filter)), count_property_(std::move(count_property)) {}
  std::string get_operator_name() const override { return "OptionalSuffixDistinctCountOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                            Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto anchors = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(anchor_));
    auto filter = filter_->bind(&storage, params);
    const auto& predicate = filter->Cast<VertexExprBase>();
    std::vector<DirectedView> first, second;
    for (const auto& label : first_) first.push_back(directed_view(graph, label, first_in_));
    for (const auto& label : second_) second.push_back(directed_view(graph, label, second_in_));
    struct Group { int64_t key; bool null_key; int64_t count = 0;
      phmap::flat_hash_set<int64_t> middle; };
    std::vector<Group> groups;
    phmap::flat_hash_map<std::pair<bool, int64_t>, size_t> positions;
    phmap::flat_hash_map<int64_t, std::vector<VertexRecord>> reachable;
    phmap::flat_hash_map<int64_t, int64_t> degrees;
    if (key_ < 0) groups.push_back({0, false, 0, {}});
    bool disjoint = !count_property_.empty();
    phmap::flat_hash_set<int64_t> all_middle;
    using CountColumn = StorageReadInterface::vertex_column_t<int64_t>;
    std::vector<std::shared_ptr<CountColumn>> counts_by_label(graph.schema().vertex_label_frontier());
    if (disjoint) {
      for (auto label : anchors->get_labels_set()) {
        counts_by_label[label] = std::dynamic_pointer_cast<CountColumn>(
            graph.GetVertexPropColumn(label, count_property_));
        if (!counts_by_label[label]) disjoint = false;
      }
    }
    // Validate the partition on visible edges of this query's selected anchors.
    // Both parallel anchor edges and a shared intermediate invalidate summing
    // stored counts. No schema-level uniqueness assumption is made.
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      if (anchors->is_optional() && !anchors->has_value(row)) continue;
      const auto anchor = anchors->get_vertex(row);
      const auto anchor_id = encode_unique_vertex_id(anchor.label_, anchor.vid_);
      if (reachable.contains(anchor_id)) continue;
      std::vector<VertexRecord> vertices;
      phmap::flat_hash_set<int64_t> seen;
      if (predicate.eval_vertex(anchor.label_, anchor.vid_).IsTrue()) {
        for (const auto& view : first) {
          if (view.from != anchor.label_) continue;
          const auto edges = view.edges.get_edges(anchor.vid_);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            const auto vid = it.get_vertex();
            if (!graph.IsValidVertex(view.to, vid)) continue;
            const auto id = encode_unique_vertex_id(view.to, vid);
            if (disjoint && !all_middle.insert(id).second) disjoint = false;
            if (seen.insert(id).second) vertices.emplace_back(view.to, vid);
          }
        }
      }
      reachable.emplace(anchor_id, std::move(vertices));
    }
    if (disjoint) VLOG(1) << "Verified disjoint suffix index count rollup";
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      size_t slot = 0;
      if (key_ >= 0) {
        const auto keys = ctx.get(key_);
        const bool null_key = !keys->has_value(row);
        const auto key = null_key ? 0 : keys->get_elem(row).GetValue<int64_t>();
        auto found = positions.emplace(std::make_pair(null_key, key), groups.size());
        if (found.second) groups.push_back({key, null_key, 0, {}});
        slot = found.first->second;
      }
      if (anchors->is_optional() && !anchors->has_value(row)) continue;
      const auto anchor = anchors->get_vertex(row);
      const auto anchor_id = encode_unique_vertex_id(anchor.label_, anchor.vid_);
      const auto cached = reachable.find(anchor_id);
      auto& group = groups[slot];
      if (disjoint) {
        if (!cached->second.empty() && group.middle.insert(anchor_id).second)
          group.count += counts_by_label[anchor.label_]->get_view(anchor.vid_);
        continue;
      }
      for (const auto& middle : cached->second) {
        const auto middle_id = encode_unique_vertex_id(middle.label_, middle.vid_);
        if (!group.middle.insert(middle_id).second) continue;
        auto degree = degrees.find(middle_id);
        if (degree == degrees.end()) {
          int64_t count = 0;
          for (const auto& view : second) {
            if (view.from != middle.label_) continue;
            const auto edges = view.edges.get_edges(middle.vid_);
            for (auto it = edges.begin(); it != edges.end(); ++it)
              if (graph.IsValidVertex(view.to, it.get_vertex())) ++count;
          }
          degree = degrees.emplace(middle_id, count).first;
        }
        group.count += degree->second;
      }
    }
    ValueColumnBuilder<int64_t> keys, counts;
    for (const auto& group : groups) {
      if (key_ >= 0) {
        if (group.null_key) keys.push_back_null();
        else keys.push_back_opt(group.key);
      }
      counts.push_back_opt(group.count);
    }
    Context result;
    if (key_ >= 0) result.set(key_out_, keys.finish());
    result.set(count_out_, counts.finish());
    return result;
  }
 private:
  std::vector<LabelTriplet> first_, second_;
  bool first_in_, second_in_;
  int anchor_, key_, key_out_, count_out_;
  std::unique_ptr<ExprBase> filter_;
  std::string count_property_;
};

// Count an inner expansion directly by an upstream vertex and its neighbor.
// Every input row and parallel edge contributes, as COUNT requires.
class FilteredNeighborPairCountOpr : public IOperator {
 public:
  FilteredNeighborPairCountOpr(LabelTriplet label, bool incoming, int input,
      int owner, int neighbor, int count, std::unique_ptr<ExprBase> predicate, bool rollup)
      : label_(label), incoming_(incoming), input_(input), owner_(owner),
        neighbor_(neighbor), count_(count), predicate_(std::move(predicate)), rollup_(rollup) {}
  std::string get_operator_name() const override { return "FilteredNeighborPairCountOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                            Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto view = directed_view(graph, label_, incoming_);
    auto bound = predicate_->bind(&storage, params);
    const auto& predicate = bound->Cast<VertexExprBase>();
    std::vector<uint8_t> accepted(graph.GetVertexSet(view.to).size(), 0);
    for (size_t v = 0; v < accepted.size(); ++v) {
      if (graph.IsValidVertex(view.to, v)) {
        accepted[v] = predicate.eval_vertex(view.to, v).IsTrue();
      }
    }
    const auto inputs = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_));
    const auto owners = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(owner_));
    if (rollup_) {
      // Invert the COUNT/MAX computation: scan each accepted neighbor once,
      // count its owners in a reusable dense array, then emit its maximum.
      // Duplicate upstream rows remain duplicate owner entries.
      phmap::flat_hash_map<int64_t, size_t> owner_positions;
      std::vector<std::vector<size_t>> input_owners(graph.GetVertexSet(view.from).size());
      for (size_t i = 0; i < ctx.row_num(); ++i) {
        if (inputs->is_optional() && !inputs->has_value(i)) { continue; }
        const auto input = inputs->get_vertex(i);
        if (input.label_ != view.from) { continue; }
        const bool null_owner = owners->is_optional() && !owners->has_value(i);
        const auto owner = owners->get_vertex(i);
        const auto key = null_owner ? -1 : encode_unique_vertex_id(owner.label_, owner.vid_);
        const auto slot = owner_positions.emplace(key, owner_positions.size());
        input_owners[input.vid_].push_back(slot.first->second);
      }
      std::vector<int64_t> owner_counts(owner_positions.size(), 0);
      std::vector<size_t> touched;
      const auto reverse = directed_view(graph, label_, !incoming_);
      MLVertexColumnBuilder keys;
      ValueColumnBuilder<int64_t> counts;
      for (size_t neighbor = 0; neighbor < accepted.size(); ++neighbor) {
        if (!accepted[neighbor]) { continue; }
        int64_t maximum = 0;
        const auto edges = reverse.edges.get_edges(neighbor);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
          for (auto owner : input_owners[edge.get_vertex()]) {
            if (owner_counts[owner] == 0) { touched.push_back(owner); }
            maximum = std::max(maximum, ++owner_counts[owner]);
          }
        }
        if (maximum > 0) {
          keys.push_back_opt(VertexRecord(view.to, neighbor));
          counts.push_back_opt(maximum);
        }
        for (auto owner : touched) { owner_counts[owner] = 0; }
        touched.clear();
      }
      Context result;
      result.set(neighbor_, keys.finish()); result.set(count_, counts.finish());
      return result;
    }
    struct Row { VertexRecord owner; bool null_owner; vid_t neighbor; int64_t count; };
    std::vector<Row> rows;
    phmap::flat_hash_map<std::pair<int64_t, vid_t>, size_t> positions;
    for (size_t i = 0; i < ctx.row_num(); ++i) {
      if (inputs->is_optional() && !inputs->has_value(i)) { continue; }
      const auto input = inputs->get_vertex(i);
      if (input.label_ != view.from) { continue; }
      const bool null_owner = owners->is_optional() && !owners->has_value(i);
      const auto owner = owners->get_vertex(i);
      const auto key = null_owner ? -1 : encode_unique_vertex_id(owner.label_, owner.vid_);
      const auto edges = view.edges.get_edges(input.vid_);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        const auto next = it.get_vertex();
        if (!accepted[next]) { continue; }
        auto pos = positions.emplace(std::make_pair(key, next), rows.size());
        if (pos.second) { rows.push_back({owner, null_owner, next, 0}); }
        ++rows[pos.first->second].count;
      }
    }
    MLVertexColumnBuilder owners_out, neighbors_out;
    ValueColumnBuilder<int64_t> counts;
    for (const auto& row : rows) {
      if (row.null_owner) { owners_out.push_back_null(); }
      else { owners_out.push_back_opt(row.owner); }
      neighbors_out.push_back_opt(VertexRecord(view.to, row.neighbor));
      counts.push_back_opt(row.count);
    }
    Context result;
    result.set(owner_, owners_out.finish());
    result.set(neighbor_, neighbors_out.finish());
    result.set(count_, counts.finish());
    return result;
  }
 private:
  LabelTriplet label_;
  bool incoming_;
  int input_, owner_, neighbor_, count_;
  std::unique_ptr<ExprBase> predicate_;
  bool rollup_;
};

// A -> B -> C -> D(filter), grouped COUNT(DISTINCT B). The C/D suffix
// only determines existence; leave final projection/grouping to the originals.
class ThreeHopDistinctFilterOpr : public IOperator {
 public:
  ThreeHopDistinctFilterOpr(std::vector<LabelTriplet> first,
      std::vector<LabelTriplet> second, LabelTriplet third,
      bool in1, bool in2, bool in3, int input, int counted,
      std::unique_ptr<ExprBase> predicate, std::unique_ptr<IOperator> project,
      std::unique_ptr<IOperator> group,
      std::vector<std::pair<int, std::set<std::string>>> key_sources,
      std::vector<std::pair<int, int>> key_outputs, int count_out)
      : first_(std::move(first)), second_(std::move(second)), third_(third),
        in1_(in1), in2_(in2), in3_(in3), input_(input), counted_(counted),
        predicate_(std::move(predicate)), project_(std::move(project)), group_(std::move(group)),
        key_sources_(std::move(key_sources)), key_outputs_(std::move(key_outputs)), count_out_(count_out) {}
  std::string get_operator_name() const override { return "ThreeHopDistinctFilterOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                            Context&& ctx, OprTimer* timer) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto last = directed_view(graph, third_, in3_);
    auto bound = predicate_->bind(&storage, params);
    const auto& predicate = bound->Cast<VertexExprBase>();
    std::vector<uint8_t> accepted(graph.GetVertexSet(last.to).size(), 0);
    for (size_t v = 0; v < accepted.size(); ++v) {
      if (graph.IsValidVertex(last.to, v)) { accepted[v] = predicate.eval_vertex(last.to, v).IsTrue(); }
    }
    std::vector<uint8_t> middle_match(graph.GetVertexSet(last.from).size(), 0);
    std::vector<vid_t> qualifying_middle;
    const auto reverse_last = directed_view(graph, third_, !in3_);
    for (size_t v = 0; v < accepted.size(); ++v) {
      if (!accepted[v]) { continue; }
      const auto edges = reverse_last.edges.get_edges(v);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        const auto middle = it.get_vertex();
        if (!middle_match[middle]) {
          middle_match[middle] = 1;
          qualifying_middle.push_back(middle);
        }
      }
    }
    auto matches_middle = [&](vid_t middle) { return middle_match[middle] != 0; };
    std::vector<DirectedView> first_views, second_views;
    for (const auto& label : first_) { first_views.push_back(directed_view(graph, label, in1_)); }
    for (const auto& label : second_) { second_views.push_back(directed_view(graph, label, in2_)); }
    const auto inputs = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_));
    std::vector<DirectedView> reverse_views;
    for (const auto& label : second_) { reverse_views.push_back(directed_view(graph, label, !in2_)); }
    auto edge_slots = [](const NbrList& list) -> uint64_t {
      if (list.start_ptr == list.end_ptr) { return 0; }
      return (static_cast<const char*>(list.end_ptr) - static_cast<const char*>(list.start_ptr)) / list.cfg.stride;
    };
    uint64_t forward_work = 0, reverse_work = 0;
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      if (inputs->is_optional() && !inputs->has_value(row)) { continue; }
      const auto input = inputs->get_vertex(row);
      for (const auto& view : first_views) {
        if (input.label_ == view.from) { forward_work += edge_slots(view.edges.get_edges(input.vid_)); }
      }
    }
    for (const auto& view : reverse_views) {
      for (auto middle : qualifying_middle) { reverse_work += edge_slots(view.edges.get_edges(middle)); }
    }
    const auto* reverse_disabled = std::getenv("NEUG_DISABLE_REVERSE_DISTINCT_FILTER");
    const bool use_reverse = reverse_work <= forward_work &&
        !(reverse_disabled && std::string_view(reverse_disabled) == "1");
    std::vector<std::vector<uint64_t>> qualifying(graph.schema().vertex_label_frontier());
    if (use_reverse) {
      for (const auto& view : reverse_views) {
        auto& bitmap = qualifying[view.to];
        bitmap.resize((graph.GetVertexSet(view.to).size() + 63) / 64, 0);
        for (auto middle : qualifying_middle) {
          const auto edges = view.edges.get_edges(middle);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            const auto id = it.get_vertex(); bitmap[id / 64] |= uint64_t(1) << (id % 64);
          }
        }
      }
    }
    VLOG(1) << "ThreeHopDistinctFilterOpr reverse=" << use_reverse
            << " reverse_slots=" << reverse_work << " forward_slots=" << forward_work;
    // A primary key (or the vertex itself) in each source's group keys
    // makes grouping by source identities equivalent. Multi-label property
    // groups fall back because primary key values can overlap across labels.
    bool direct_rollup = !key_sources_.empty() && key_sources_.size() <= 4;
    std::vector<std::shared_ptr<IVertexColumn>> sources;
    for (const auto& source : key_sources_) {
      auto column = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(source.first));
      if (!column) { direct_rollup = false; break; }
      const auto labels = column->get_labels_set();
      if (!source.second.count("")) {
        if (labels.size() > 1 || (!labels.empty() && (graph.schema().get_vertex_primary_key(*labels.begin()).size() != 1 || !source.second.count(
              graph.schema().get_vertex_primary_key_name(*labels.begin()))))) {
          direct_rollup = false;
        }
      }
      sources.push_back(std::move(column));
    }
    const auto* disabled = std::getenv("NEUG_DISABLE_DISTINCT_IDENTITY_ROLLUP");
    if (disabled && std::string_view(disabled) == "1") { direct_rollup = false; }
    std::vector<size_t> offsets;
    MLVertexColumnBuilder counted;
    struct KeyHash {
      size_t operator()(const std::array<int64_t, 4>& key) const {
        return phmap::Hash<std::pair<std::pair<int64_t,int64_t>, std::pair<int64_t,int64_t>>>()(
            {{key[0],key[1]},{key[2],key[3]}});
      }
    };
    phmap::flat_hash_map<std::array<int64_t, 4>, size_t, KeyHash> groups;
    phmap::flat_hash_set<std::pair<size_t, int64_t>> distinct;
    std::vector<int64_t> counts;
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      if (inputs->is_optional() && !inputs->has_value(row)) { continue; }
      const auto input = inputs->get_vertex(row);
      std::array<int64_t, 4> key{-2, -2, -2, -2};
      size_t group_id = std::numeric_limits<size_t>::max();
      if (direct_rollup) {
        for (size_t i = 0; i < sources.size(); ++i) {
          if (sources[i]->is_optional() && !sources[i]->has_value(row)) { key[i] = -1; }
          else {
            const auto v = sources[i]->get_vertex(row);
            key[i] = encode_unique_vertex_id(v.label_, v.vid_);
          }
        }
      }
      for (const auto& first : first_views) {
        if (input.label_ != first.from) { continue; }
        const auto candidates = first.edges.get_edges(input.vid_);
        for (auto candidate = candidates.begin(); candidate != candidates.end(); ++candidate) {
          bool found = false;
          if (use_reverse) {
            const auto id = candidate.get_vertex();
            found = (qualifying[first.to][id / 64] & (uint64_t(1) << (id % 64))) != 0;
          }
          for (const auto& second : second_views) {
            if (use_reverse) { break; }
            if (second.from != first.to) { continue; }
            const auto edges = second.edges.get_edges(candidate.get_vertex());
            for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
              if (matches_middle(edge.get_vertex())) { found = true; break; }
            }
            if (found) { break; }
          }
          if (found) {
            if (direct_rollup) {
              if (group_id == std::numeric_limits<size_t>::max()) {
                const auto pos = groups.emplace(key, counts.size());
                group_id = pos.first->second;
                if (pos.second) {
                  counts.push_back(0);
                  offsets.push_back(row);
                  counted.push_back_opt(VertexRecord(first.to, candidate.get_vertex()));
                }
              }
              if (distinct.emplace(group_id, encode_unique_vertex_id(first.to, candidate.get_vertex())).second) {
                ++counts[group_id];
              }
            } else {
              offsets.push_back(row);
              counted.push_back_opt(VertexRecord(first.to, candidate.get_vertex()));
            }
          }
        }
      }
    }
    ctx.reshuffle(offsets);
    ctx.set(counted_, counted.finish());
    auto projected = project_->Eval(storage, params, std::move(ctx), timer);
    if (!projected) { return projected; }
    if (direct_rollup) {
      Context result;
      for (const auto& output : key_outputs_) {
        result.set(output.second, projected.value().get(output.first));
      }
      ValueColumnBuilder<int64_t> values;
      for (auto count : counts) { values.push_back_opt(count); }
      result.set(count_out_, values.finish());
      VLOG(1) << "ThreeHopDistinctFilterOpr used identity-key DISTINCT rollup";
      return result;
    }
    return group_->Eval(storage, params, std::move(projected.value()), timer);
  }
 private:
  std::vector<LabelTriplet> first_, second_;
  LabelTriplet third_;
  bool in1_, in2_, in3_;
  int input_, counted_;
  std::unique_ptr<ExprBase> predicate_;
  std::unique_ptr<IOperator> project_, group_;
  std::vector<std::pair<int, std::set<std::string>>> key_sources_;
  std::vector<std::pair<int, int>> key_outputs_;
  int count_out_;
};

// A -> B(filter), A -> C; group by C identity and count DISTINCT A/B.
// Fetch C once per A and project its attributes only once per output group.
class ForkDistinctAggregateOpr : public IOperator {
 public:
  ForkDistinctAggregateOpr(std::vector<LabelTriplet> items, LabelTriplet owners,
      bool items_in, bool owners_in, int input, int item, int owner,
      int input_count, int item_count, SpecialPredicateConfig filter,
      std::unique_ptr<IOperator> project, std::vector<std::pair<int, int>> keys)
      : items_(std::move(items)), owners_(owners), items_in_(items_in),
        owners_in_(owners_in), input_(input), item_(item), owner_(owner),
        input_count_(input_count), item_count_(item_count), filter_(std::move(filter)),
        project_(std::move(project)), keys_(std::move(keys)) {}
  std::string get_operator_name() const override { return "ForkDistinctAggregateOpr"; }
  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap& params,
                            Context&& ctx, OprTimer* timer) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto owner_view = directed_view(graph, owners_, owners_in_);
    std::vector<DirectedView> item_views;
    std::vector<SLVertexPropertyGetter<DateTime>> dates;
    for (const auto& label : items_) {
      item_views.push_back(directed_view(graph, label, items_in_));
      dates.emplace_back(storage, item_views.back().to, filter_.property_name);
    }
    const auto& lower = filter_.comparison_value(params, 0);
    const auto& upper = filter_.comparison_value(params, 1);
    const bool null_bound = lower.IsNull() || upper.IsNull();
    BetweenCmp<DateTime> cmp;
    if (!null_bound) {
      cmp = BetweenCmp<DateTime>(lower.GetValue<DateTime>(), upper.GetValue<DateTime>(),
                                 filter_.lower_inclusive, filter_.upper_inclusive);
    }
    auto inputs = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_));
    const size_t unset = std::numeric_limits<size_t>::max();
    std::vector<size_t> group_by_owner(graph.GetVertexSet(owner_view.to).size(), unset);
    phmap::flat_hash_set<vid_t> processed_inputs;
    phmap::flat_hash_set<std::pair<vid_t, vid_t>> distinct_inputs;
    phmap::flat_hash_set<std::pair<vid_t, int64_t>> distinct_items;
    std::vector<int64_t> input_counts, item_counts;
    std::vector<size_t> offsets;
    MLVertexColumnBuilder item_representatives, owner_representatives;
    std::vector<VertexRecord> accepted_items;
    for (size_t row = 0; !null_bound && row < ctx.row_num(); ++row) {
      if (inputs->is_optional() && !inputs->has_value(row)) { continue; }
      const auto input = inputs->get_vertex(row);
      if (input.label_ != owner_view.from || !processed_inputs.insert(input.vid_).second) { continue; }
      accepted_items.clear();
      for (size_t j = 0; j < item_views.size(); ++j) {
        const auto& view = item_views[j];
        const auto edges = view.edges.get_edges(input.vid_);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
          auto id = edge.get_vertex();
          if (cmp(dates[j].get(view.to, id))) { accepted_items.emplace_back(view.to, id); }
        }
      }
      if (accepted_items.empty()) { continue; }
      const auto owners = owner_view.edges.get_edges(input.vid_);
      for (auto owner = owners.begin(); owner != owners.end(); ++owner) {
        const auto id = owner.get_vertex();
        if (!distinct_inputs.emplace(id, input.vid_).second) { continue; }
        auto& group = group_by_owner[id];
        if (group == unset) {
          group = input_counts.size(); input_counts.push_back(0); item_counts.push_back(0);
          offsets.push_back(row);
          item_representatives.push_back_opt(accepted_items.front());
          owner_representatives.push_back_opt(VertexRecord(owner_view.to, id));
        }
        ++input_counts[group];
        for (const auto& item : accepted_items) {
          if (distinct_items.emplace(id, encode_unique_vertex_id(item.label_, item.vid_)).second) {
            ++item_counts[group];
          }
        }
      }
    }
    ctx.reshuffle(offsets);
    ctx.set(item_, item_representatives.finish()); ctx.set(owner_, owner_representatives.finish());
    auto projected = project_->Eval(storage, params, std::move(ctx), timer);
    if (!projected) { return projected; }
    Context result;
    for (const auto& key : keys_) { result.set(key.second, projected.value().get(key.first)); }
    ValueColumnBuilder<int64_t> first, second;
    for (auto count : input_counts) { first.push_back_opt(count); }
    for (auto count : item_counts) { second.push_back_opt(count); }
    result.set(input_count_, first.finish()); result.set(item_count_, second.finish());
    return result;
  }
 private:
  std::vector<LabelTriplet> items_;
  LabelTriplet owners_;
  bool items_in_, owners_in_;
  int input_, item_, owner_, input_count_, item_count_;
  SpecialPredicateConfig filter_;
  std::unique_ptr<IOperator> project_;
  std::vector<std::pair<int, int>> keys_;
};

class DirectDegreeAggregateOpr : public IOperator {
 public:
  DirectDegreeAggregateOpr(LabelTriplet label, bool target_is_src,
                           int key_alias, int count_alias)
      : label_(label),
        target_is_src_(target_is_src),
        key_alias_(key_alias),
        count_alias_(count_alias) {}

  std::string get_operator_name() const override {
    return "DirectDegreeAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    const label_t target_label =
        target_is_src_ ? label_.src_label : label_.dst_label;
    const label_t neighbor_label =
        target_is_src_ ? label_.dst_label : label_.src_label;
    const auto view =
        target_is_src_
            ? graph.GetGenericOutgoingGraphView(target_label, neighbor_label,
                                                label_.edge_label)
            : graph.GetGenericIncomingGraphView(target_label, neighbor_label,
                                                label_.edge_label);
    const auto vertices = graph.GetVertexSet(target_label);
    const size_t workers = worker_count(params, vertices.size());
    std::vector<std::vector<DegreeRow>> rows(workers);

    group_by_detail::parallel_for_ranges(
        vertices.size(), workers,
        [&](size_t begin, size_t end, size_t worker) {
          auto& output = rows[worker];
          output.reserve(end - begin);
          for (size_t index = begin; index < end; ++index) {
            const auto vid = static_cast<vid_t>(index);
            if (!graph.IsValidVertex(target_label, vid)) {
              continue;
            }
            int64_t degree = 0;
            const auto edges = view.get_edges(vid);
            for (auto it = edges.begin(); it != edges.end(); ++it) {
              ++degree;
            }
            if (degree != 0) {
              output.push_back(
                  {graph.GetVertexId(target_label, vid).as_int64(), degree});
            }
          }
        });

    size_t row_count = 0;
    for (const auto& worker_rows : rows) {
      row_count += worker_rows.size();
    }
    ValueColumnBuilder<int64_t> key_builder;
    ValueColumnBuilder<int64_t> count_builder;
    key_builder.reserve(row_count);
    count_builder.reserve(row_count);
    for (const auto& worker_rows : rows) {
      for (const auto& row : worker_rows) {
        key_builder.push_back_opt(row.oid);
        count_builder.push_back_opt(row.degree);
      }
    }

    Context result;
    result.set(key_alias_, key_builder.finish());
    result.set(count_alias_, count_builder.finish());
    return result;
  }

 private:
  LabelTriplet label_;
  bool target_is_src_;
  int key_alias_;
  int count_alias_;
};

struct MessageAggregateViews {
  label_t message_label;
  GenericView likes;
  GenericView creators;
  size_t begin;
  size_t end;
};

class CreatorLikesAggregateOpr : public IOperator {
 public:
  CreatorLikesAggregateOpr(std::vector<LabelTriplet> like_labels,
                           std::vector<LabelTriplet> creator_labels,
                           label_t creator_label, int key_alias,
                           int count_alias,
                           std::optional<int32_t> fill_property_id =
                               std::nullopt)
      : like_labels_(std::move(like_labels)),
        creator_labels_(std::move(creator_labels)),
        creator_label_(creator_label),
        key_alias_(key_alias),
        count_alias_(count_alias),
        fill_property_id_(fill_property_id) {}

  std::string get_operator_name() const override {
    return fill_property_id_.has_value() ? "FusedCreatorLikesFillOpr"
                                         : "CreatorLikesAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer* timer) override {
    if (fill_property_id_.has_value() && timer)
      timer->mark_fill_writeback_covered();
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    std::unordered_map<label_t, LabelTriplet> creator_by_message;
    for (const auto& label : creator_labels_) {
      creator_by_message.emplace(label.src_label, label);
    }

    std::vector<MessageAggregateViews> message_views;
    message_views.reserve(like_labels_.size());
    size_t message_count = 0;
    for (const auto& like : like_labels_) {
      const auto creator = creator_by_message.at(like.dst_label);
      const auto vertices = graph.GetVertexSet(like.dst_label);
      message_views.push_back(
          {like.dst_label,
           graph.GetGenericIncomingGraphView(like.dst_label, like.src_label,
                                             like.edge_label),
           graph.GetGenericOutgoingGraphView(
               creator.src_label, creator.dst_label, creator.edge_label),
           message_count, message_count + vertices.size()});
      message_count += vertices.size();
    }

    const size_t creators = graph.GetVertexSet(creator_label_).size();
    const size_t workers = worker_count(params, message_count);
    std::vector<std::vector<int64_t>> partial_counts(
        workers, std::vector<int64_t>(creators, 0));
    group_by_detail::parallel_for_ranges(
        message_count, workers,
        [&](size_t begin, size_t end, size_t worker) {
          auto& counts = partial_counts[worker];
          for (const auto& views : message_views) {
            const size_t local_begin = std::max(begin, views.begin);
            const size_t local_end = std::min(end, views.end);
            for (size_t global = local_begin; global < local_end; ++global) {
              const auto message = static_cast<vid_t>(global - views.begin);
              if (!graph.IsValidVertex(views.message_label, message)) {
                continue;
              }
              int64_t like_count = 0;
              const auto likes = views.likes.get_edges(message);
              for (auto it = likes.begin(); it != likes.end(); ++it) {
                ++like_count;
              }
              if (like_count == 0) {
                continue;
              }
              const auto creator_edges = views.creators.get_edges(message);
              for (auto it = creator_edges.begin(); it != creator_edges.end();
                   ++it) {
                counts[it.get_vertex()] += like_count;
              }
            }
          }
        });

    ValueColumnBuilder<int64_t> key_builder;
    ValueColumnBuilder<int64_t> count_builder;
    key_builder.reserve(creators);
    count_builder.reserve(creators);
    auto* update_graph = fill_property_id_.has_value()
                             ? dynamic_cast<StorageUpdateInterface*>(
                                   &graph_interface)
                             : nullptr;
    if (fill_property_id_.has_value() && update_graph == nullptr) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_NOT_SUPPORTED,
          "Fused creator/likes FILL requires writable storage"));
    }
    for (size_t creator = 0; creator < creators; ++creator) {
      int64_t count = 0;
      for (const auto& partial : partial_counts) {
        count += partial[creator];
      }
      if (count != 0 && graph.IsValidVertex(creator_label_, creator)) {
        if (fill_property_id_.has_value()) {
          ScopedFillWritebackCapture writeback(timer);
          update_graph->UpdateVertexProperty(
              creator_label_, static_cast<vid_t>(creator),
              *fill_property_id_, Property::From(count));
        }
        key_builder.push_back_opt(
            graph.GetVertexId(creator_label_, creator).as_int64());
        count_builder.push_back_opt(count);
      }
    }

    Context result;
    result.set(key_alias_, key_builder.finish());
    result.set(count_alias_, count_builder.finish());
    return result;
  }

 private:
  std::vector<LabelTriplet> like_labels_;
  std::vector<LabelTriplet> creator_labels_;
  label_t creator_label_;
  int key_alias_;
  int count_alias_;
  std::optional<int32_t> fill_property_id_;
};

class FusedTwoHopVertexPropertyFillOpr : public IOperator {
 public:
  FusedTwoHopVertexPropertyFillOpr(
      LabelTriplet source_path, LabelTriplet target_path,
      label_t location_label, label_t value_label, label_t target_label,
      int source_property_id, bool source_is_primary_key,
      int target_property_id, int output_alias)
      : source_path_(source_path),
        target_path_(target_path),
        location_label_(location_label),
        value_label_(value_label),
        target_label_(target_label),
        source_property_id_(source_property_id),
        source_is_primary_key_(source_is_primary_key),
        target_property_id_(target_property_id),
        output_alias_(output_alias) {}

  std::string get_operator_name() const override {
    return "FusedTwoHopVertexPropertyFillOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap&, Context&&, OprTimer* timer) override {
    if (timer) timer->mark_fill_writeback_covered();
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto* update_graph =
        dynamic_cast<StorageUpdateInterface*>(&graph_interface);
    if (update_graph == nullptr) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_NOT_SUPPORTED,
          "Fused two-hop FILL requires writable storage"));
    }

    const auto values = graph.GetGenericOutgoingGraphView(
        location_label_, value_label_, source_path_.edge_label);
    const auto targets = graph.GetGenericIncomingGraphView(
        location_label_, target_label_, target_path_.edge_label);
    const auto locations = graph.GetVertexSet(location_label_);
    ValueColumnBuilder<int64_t> output_builder;
    for (size_t location_index = 0; location_index < locations.size();
         ++location_index) {
      const auto location = static_cast<vid_t>(location_index);
      if (!graph.IsValidVertex(location_label_, location)) {
        continue;
      }
      const auto value_edges = values.get_edges(location);
      for (auto value = value_edges.begin(); value != value_edges.end();
           ++value) {
        const auto source_vertex = value.get_vertex();
        const auto property =
            source_is_primary_key_
                ? Property::From(
                      graph.GetVertexId(value_label_, source_vertex).as_int64())
                : graph.GetVertexProperty(value_label_, source_vertex,
                                          source_property_id_);
        if (property.type() == DataTypeId::kEmpty) {
          RETURN_ERROR(neug::Status(
              neug::StatusCode::ERR_INVALID_ARGUMENT,
              "NULL property value is not supported by vertex FILL"));
        }
        const auto target_edges = targets.get_edges(location);
        for (auto target = target_edges.begin(); target != target_edges.end();
             ++target) {
          const auto target_vid = target.get_vertex();
          {
            ScopedFillWritebackCapture writeback(timer);
            update_graph->UpdateVertexProperty(
                target_label_, target_vid, target_property_id_, property);
          }
          output_builder.push_back_opt(
              graph.GetVertexId(target_label_, target_vid).as_int64());
        }
      }
    }
    Context result;
    result.set(output_alias_, output_builder.finish());
    return result;
  }

 private:
  LabelTriplet source_path_;
  LabelTriplet target_path_;
  label_t location_label_;
  label_t value_label_;
  label_t target_label_;
  int source_property_id_;
  bool source_is_primary_key_;
  int target_property_id_;
  int output_alias_;
};

uint64_t vertex_pair_key(vid_t source, vid_t destination) {
  return (static_cast<uint64_t>(source) << 32) |
         static_cast<uint64_t>(destination);
}

class FusedBiReplyCountsFillOpr : public IOperator {
 public:
  FusedBiReplyCountsFillOpr(bool reverse, std::string reply_property,
                            std::string post_property,
                            std::string mirror_reply_property,
                            std::vector<int> output_aliases)
      : reverse_(reverse),
        reply_property_(std::move(reply_property)),
        post_property_(std::move(post_property)),
        mirror_reply_property_(std::move(mirror_reply_property)),
        output_aliases_(std::move(output_aliases)) {}

  std::string get_operator_name() const override {
    return "FusedBiReplyCountsFillOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer* timer) override {
    if (timer) timer->mark_fill_writeback_covered();
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    if (!graph_interface.writable()) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_NOT_SUPPORTED,
          "Fused BI reply-count FILL requires writable storage"));
    }

    const auto& schema = graph.schema();
    const auto person_label = schema.get_vertex_label_id("PERSON");
    const auto comment_label = schema.get_vertex_label_id("COMMENT");
    const auto post_label = schema.get_vertex_label_id("POST");
    const auto knows_label = schema.get_edge_label_id("KNOWS");
    const auto creator_label = schema.get_edge_label_id("HASCREATOR");
    const auto reply_label = schema.get_edge_label_id("REPLYOF");

    const auto knows = graph.GetGenericOutgoingGraphView(
        person_label, person_label, knows_label);
    const auto people = graph.GetVertexSet(person_label);
    std::unordered_map<uint64_t, size_t> pair_indexes;
    pair_indexes.reserve(people.size() * 32);
    for (size_t raw_person = 0; raw_person < people.size(); ++raw_person) {
      const auto person = static_cast<vid_t>(raw_person);
      if (!graph.IsValidVertex(person_label, person)) {
        continue;
      }
      const auto edges = knows.get_edges(person);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
        const auto key = vertex_pair_key(person, edge.get_vertex());
        if (!pair_indexes.contains(key)) {
          pair_indexes.emplace(key, pair_indexes.size());
        }
      }
    }
    const auto& pair_index_view = pair_indexes;

    const size_t pair_count = pair_indexes.size();
    auto reply_counts = std::make_unique<std::atomic<int64_t>[]>(pair_count);
    auto post_counts = std::make_unique<std::atomic<int64_t>[]>(pair_count);
    for (size_t index = 0; index < pair_count; ++index) {
      reply_counts[index].store(0, std::memory_order_relaxed);
      post_counts[index].store(0, std::memory_order_relaxed);
    }

    const auto comment_creators = graph.GetGenericOutgoingGraphView(
        comment_label, person_label, creator_label);
    const auto post_creators = graph.GetGenericOutgoingGraphView(
        post_label, person_label, creator_label);
    const auto replies_to_comments = graph.GetGenericOutgoingGraphView(
        comment_label, comment_label, reply_label);
    const auto replies_to_posts = graph.GetGenericOutgoingGraphView(
        comment_label, post_label, reply_label);
    const auto comments = graph.GetVertexSet(comment_label);

    auto count_interaction = [&](vid_t source_person, vid_t target_person,
                                 bool targets_post) {
      const auto key = reverse_
                           ? vertex_pair_key(target_person, source_person)
                           : vertex_pair_key(source_person, target_person);
      const auto found = pair_index_view.find(key);
      if (found == pair_index_view.end()) {
        return;
      }
      reply_counts[found->second].fetch_add(1, std::memory_order_relaxed);
      if (targets_post) {
        post_counts[found->second].fetch_add(1, std::memory_order_relaxed);
      }
    };

    const size_t workers = worker_count(params, comments.size());
    group_by_detail::parallel_for_ranges(
        comments.size(), workers,
        [&](size_t begin, size_t end, size_t) {
          for (size_t raw_comment = begin; raw_comment < end; ++raw_comment) {
            const auto comment = static_cast<vid_t>(raw_comment);
            if (!graph.IsValidVertex(comment_label, comment)) {
              continue;
            }
            const auto source_creators = comment_creators.get_edges(comment);
            for (auto source = source_creators.begin();
                 source != source_creators.end(); ++source) {
              const auto comment_targets =
                  replies_to_comments.get_edges(comment);
              for (auto target = comment_targets.begin();
                   target != comment_targets.end(); ++target) {
                const auto target_creators =
                    comment_creators.get_edges(target.get_vertex());
                for (auto creator = target_creators.begin();
                     creator != target_creators.end(); ++creator) {
                  count_interaction(source.get_vertex(), creator.get_vertex(),
                                    false);
                }
              }
              const auto post_targets = replies_to_posts.get_edges(comment);
              for (auto target = post_targets.begin();
                   target != post_targets.end(); ++target) {
                const auto target_creators =
                    post_creators.get_edges(target.get_vertex());
                for (auto creator = target_creators.begin();
                     creator != target_creators.end(); ++creator) {
                  count_interaction(source.get_vertex(), creator.get_vertex(),
                                    true);
                }
              }
            }
          }
        });

    auto reply_accessor = graph.GetEdgeDataAccessor(
        person_label, person_label, knows_label, reply_property_);
    auto post_accessor = graph.GetEdgeDataAccessor(
        person_label, person_label, knows_label, post_property_);
    if (reply_accessor.is_bundled() || post_accessor.is_bundled()) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_NOT_SUPPORTED,
          "Fused BI reply-count FILL requires columnar edge properties"));
    }

    if (!mirror_reply_property_.empty()) {
      auto mirror_accessor = graph.GetEdgeDataAccessor(
          person_label, person_label, knows_label, mirror_reply_property_);
      if (mirror_accessor.is_bundled()) {
        RETURN_ERROR(neug::Status(
            neug::StatusCode::ERR_NOT_SUPPORTED,
            "Fused BI reply-count FILL requires columnar edge properties"));
      }
      for (size_t raw_person = 0; raw_person < people.size(); ++raw_person) {
        const auto person = static_cast<vid_t>(raw_person);
        if (!graph.IsValidVertex(person_label, person)) {
          continue;
        }
        const auto edges = knows.get_edges(person);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
          const auto found = pair_index_view.find(
              vertex_pair_key(person, edge.get_vertex()));
          if (found == pair_index_view.end()) {
            continue;
          }
          const auto replies =
              reply_counts[found->second].load(std::memory_order_relaxed);
          if (replies != 0) {
            ScopedFillWriteback writeback(timer);
            mirror_accessor.set_data(edge, Property::From(replies), 0);
          }
        }
      }
    }

    size_t updated = 0;
    for (size_t raw_person = 0; raw_person < people.size(); ++raw_person) {
      const auto person = static_cast<vid_t>(raw_person);
      if (!graph.IsValidVertex(person_label, person)) {
        continue;
      }
      const auto edges = knows.get_edges(person);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
        const auto found = pair_index_view.find(
            vertex_pair_key(person, edge.get_vertex()));
        if (found == pair_index_view.end()) {
          continue;
        }
        const auto replies =
            reply_counts[found->second].load(std::memory_order_relaxed);
        if (replies == 0) {
          continue;
        }
        {
          ScopedFillWriteback writeback(timer);
          reply_accessor.set_data(edge, Property::From(replies), 0);
          post_accessor.set_data(
              edge,
              Property::From(
                  post_counts[found->second].load(std::memory_order_relaxed)),
              0);
        }
        ++updated;
      }
    }

    Context result;
    if (updated != 0) {
      for (const auto alias : output_aliases_) {
        ValueColumnBuilder<int64_t> builder;
        builder.push_back_opt(0);
        result.set(alias, builder.finish());
      }
    }
    return result;
  }

 private:
  bool reverse_;
  std::string reply_property_;
  std::string post_property_;
  std::string mirror_reply_property_;
  std::vector<int> output_aliases_;
};

enum class BiInteractionKind { kReply, kLike };

class FusedBiKnowsInteractionFillOpr : public IOperator {
 public:
  FusedBiKnowsInteractionFillOpr(BiInteractionKind kind, bool reverse,
                                 std::vector<std::string> properties,
                                 std::vector<int> output_aliases)
      : kind_(kind),
        reverse_(reverse),
        properties_(std::move(properties)),
        output_aliases_(std::move(output_aliases)) {}

  std::string get_operator_name() const override {
    return "FusedBiKnowsInteractionFillOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer* timer) override {
    if (timer) timer->mark_fill_writeback_covered();
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    if (!graph_interface.writable()) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_NOT_SUPPORTED,
          "Fused BI14 interaction FILL requires writable storage"));
    }

    const auto& schema = graph.schema();
    const auto person_label = schema.get_vertex_label_id("PERSON");
    const auto comment_label = schema.get_vertex_label_id("COMMENT");
    const auto post_label = schema.get_vertex_label_id("POST");
    const auto knows_label = schema.get_edge_label_id("KNOWS");
    const auto creator_label = schema.get_edge_label_id("HASCREATOR");
    const auto interaction_label = schema.get_edge_label_id(
        kind_ == BiInteractionKind::kReply ? "REPLYOF" : "LIKES");

    const auto knows = graph.GetGenericOutgoingGraphView(
        person_label, person_label, knows_label);
    const auto people = graph.GetVertexSet(person_label);
    std::unordered_map<uint64_t, size_t> pair_indexes;
    pair_indexes.reserve(people.size() * 32);
    for (size_t raw_person = 0; raw_person < people.size(); ++raw_person) {
      const auto person = static_cast<vid_t>(raw_person);
      if (!graph.IsValidVertex(person_label, person)) {
        continue;
      }
      const auto edges = knows.get_edges(person);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
        const auto key = vertex_pair_key(person, edge.get_vertex());
        if (!pair_indexes.contains(key)) {
          pair_indexes.emplace(key, pair_indexes.size());
        }
      }
    }
    const auto& pair_index_view = pair_indexes;

    const size_t pair_count = pair_indexes.size();
    auto counts = std::make_unique<std::atomic<int64_t>[]>(pair_count);
    for (size_t index = 0; index < pair_count; ++index) {
      counts[index].store(0, std::memory_order_relaxed);
    }

    const auto comment_creators = graph.GetGenericOutgoingGraphView(
        comment_label, person_label, creator_label);
    const auto post_creators = graph.GetGenericOutgoingGraphView(
        post_label, person_label, creator_label);
    const auto comments = graph.GetVertexSet(comment_label);
    const auto posts = graph.GetVertexSet(post_label);

    auto increment = [&](vid_t first, vid_t second) {
      const auto key = reverse_ ? vertex_pair_key(second, first)
                                : vertex_pair_key(first, second);
      const auto found = pair_index_view.find(key);
      if (found != pair_index_view.end()) {
        counts[found->second].fetch_add(1, std::memory_order_relaxed);
      }
    };

    if (kind_ == BiInteractionKind::kReply) {
      const auto replies_to_comments = graph.GetGenericOutgoingGraphView(
          comment_label, comment_label, interaction_label);
      const auto replies_to_posts = graph.GetGenericOutgoingGraphView(
          comment_label, post_label, interaction_label);
      const size_t workers = worker_count(params, comments.size());
      group_by_detail::parallel_for_ranges(
          comments.size(), workers,
          [&](size_t begin, size_t end, size_t) {
            for (size_t raw_comment = begin; raw_comment < end; ++raw_comment) {
              const auto comment = static_cast<vid_t>(raw_comment);
              if (!graph.IsValidVertex(comment_label, comment)) {
                continue;
              }
              const auto sources = comment_creators.get_edges(comment);
              for (auto source = sources.begin(); source != sources.end();
                   ++source) {
                const auto comment_targets =
                    replies_to_comments.get_edges(comment);
                for (auto target = comment_targets.begin();
                     target != comment_targets.end(); ++target) {
                  const auto creators =
                      comment_creators.get_edges(target.get_vertex());
                  for (auto creator = creators.begin(); creator != creators.end();
                       ++creator) {
                    increment(source.get_vertex(), creator.get_vertex());
                  }
                }
                const auto post_targets = replies_to_posts.get_edges(comment);
                for (auto target = post_targets.begin();
                     target != post_targets.end(); ++target) {
                  const auto creators =
                      post_creators.get_edges(target.get_vertex());
                  for (auto creator = creators.begin(); creator != creators.end();
                       ++creator) {
                    increment(source.get_vertex(), creator.get_vertex());
                  }
                }
              }
            }
          });
    } else {
      const auto likes_comments = graph.GetGenericOutgoingGraphView(
          person_label, comment_label, interaction_label);
      const auto likes_posts = graph.GetGenericOutgoingGraphView(
          person_label, post_label, interaction_label);
      const size_t workers = worker_count(params, people.size());
      group_by_detail::parallel_for_ranges(
          people.size(), workers,
          [&](size_t begin, size_t end, size_t) {
            for (size_t raw_person = begin; raw_person < end; ++raw_person) {
              const auto liker = static_cast<vid_t>(raw_person);
              if (!graph.IsValidVertex(person_label, liker)) {
                continue;
              }
              const auto comment_likes = likes_comments.get_edges(liker);
              for (auto liked = comment_likes.begin();
                   liked != comment_likes.end(); ++liked) {
                const auto creators =
                    comment_creators.get_edges(liked.get_vertex());
                for (auto creator = creators.begin(); creator != creators.end();
                     ++creator) {
                  increment(liker, creator.get_vertex());
                }
              }
              const auto post_likes = likes_posts.get_edges(liker);
              for (auto liked = post_likes.begin(); liked != post_likes.end();
                   ++liked) {
                const auto creators =
                    post_creators.get_edges(liked.get_vertex());
                for (auto creator = creators.begin(); creator != creators.end();
                     ++creator) {
                  increment(liker, creator.get_vertex());
                }
              }
            }
          });
    }

    auto& writer = dynamic_cast<StorageUpdateInterface&>(graph_interface);
    std::vector<std::tuple<DataType, std::string, Property>> hidden;
    const auto names =
        schema.get_edge_property_names(person_label, person_label, knows_label);
    for (const auto& property : properties_) {
      if (std::find(names.begin(), names.end(), property) == names.end())
        hidden.emplace_back(DataType::INT64, property, Property::from_int64(0));
    }
    if (!hidden.empty()) {
      ScopedFillWriteback writeback(timer);
      auto status =
          writer.AddEdgeProperties("PERSON", "PERSON", "KNOWS", hidden, false);
      if (!status.ok())
        RETURN_ERROR(status);
    }
    const auto write_view = graph.GetGenericOutgoingGraphView(
        person_label, person_label, knows_label);
    std::vector<int64_t> multiplicity(pair_count, 0);
    for (auto person : people) {
      auto edges = write_view.get_edges(person);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge)
        ++multiplicity[pair_indexes.at(
            vertex_pair_key(person, edge.get_vertex()))];
    }
    size_t updated = 0;
    auto* ap_writer = dynamic_cast<StorageAPUpdateInterface*>(&writer);
    for (const auto& property : properties_) {
      const auto column =
          schema.get_edge_schema(person_label, person_label, knows_label)
              ->get_property_index(property);
      std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates;
      if (ap_writer)
        updates.reserve(pair_count);
      for (auto person : people) {
        const auto edges = write_view.get_edges(person);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
          const auto index =
              pair_indexes.at(vertex_pair_key(person, edge.get_vertex()));
          const auto count = counts[index].load(std::memory_order_relaxed);
          if (count < 0 ||
              (count && multiplicity[index] >
                            std::numeric_limits<int64_t>::max() / count))
            RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                                "Interaction count overflow"));
          const auto value = Property::from_int64(
              property == properties_.back() ? (count > 0 ? 1 : 0)
                                             : count * multiplicity[index]);
          if (ap_writer)
            updates.emplace_back(person, edge.get_vertex(), edge.get_offset(), value);
          else {
            ScopedFillWritebackCapture writeback(timer);
            writer.UpdateEdgeProperty(
                person_label, person, person_label, edge.get_vertex(),
                knows_label, edge.get_offset(), -1, column, value);
          }
          ++updated;
        }
      }
      if (ap_writer) {
        ScopedFillWritebackCapture writeback(timer, !updates.empty());
        auto status = ap_writer->BatchUpdateEdgePropertyForFill(
            person_label, person_label, knows_label, column, updates,
            worker_count(params, updates.size()));
        if (!status.ok())
          RETURN_ERROR(status);
      }
    }

    Context result;
    if (updated != 0) {
      for (const auto alias : output_aliases_) {
        ValueColumnBuilder<int64_t> builder;
        builder.push_back_opt(0);
        result.set(alias, builder.finish());
      }
    }
    return result;
  }

 private:
  BiInteractionKind kind_;
  bool reverse_;
  std::vector<std::string> properties_;
  std::vector<int> output_aliases_;
};

struct SourceAggregateView {
  label_t source_label;
  GenericView edges;
  size_t begin;
  size_t end;
};

class FilteredNeighborCountAggregateOpr : public IOperator {
 public:
  FilteredNeighborCountAggregateOpr(std::vector<label_t> source_labels,
                                    std::vector<LabelTriplet> edge_labels,
                                    Direction direction, label_t target_label,
                                    int key_alias, int count_alias,
                                    std::unique_ptr<ExprBase> predicate)
      : source_labels_(std::move(source_labels)),
        edge_labels_(std::move(edge_labels)),
        direction_(direction),
        target_label_(target_label),
        key_alias_(key_alias),
        count_alias_(count_alias),
        predicate_(std::move(predicate)) {}

  std::string get_operator_name() const override {
    return "FilteredNeighborCountAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&&,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    std::unordered_map<label_t, LabelTriplet> edge_by_source;
    for (const auto& label : edge_labels_) {
      edge_by_source.emplace(direction_ == Direction::kOut ? label.src_label
                                                            : label.dst_label,
                             label);
    }
    std::vector<SourceAggregateView> views;
    views.reserve(source_labels_.size());
    size_t source_count = 0;
    for (auto source_label : source_labels_) {
      const auto& label = edge_by_source.at(source_label);
      const auto vertices = graph.GetVertexSet(source_label);
      GenericView edge_view =
          direction_ == Direction::kOut
              ? graph.GetGenericOutgoingGraphView(
                    label.src_label, label.dst_label, label.edge_label)
              : graph.GetGenericIncomingGraphView(
                    label.dst_label, label.src_label, label.edge_label);
      views.push_back({source_label, edge_view, source_count,
                       source_count + vertices.size()});
      source_count += vertices.size();
    }

    const size_t targets = graph.GetVertexSet(target_label_).size();
    const size_t workers = worker_count(params, source_count);
    std::vector<std::unique_ptr<BindedExprBase>> predicates;
    predicates.reserve(workers);
    for (size_t worker = 0; worker < workers; ++worker) {
      predicates.emplace_back(predicate_->bind(&graph_interface, params));
    }
    std::vector<std::vector<int64_t>> partial_counts(
        workers, std::vector<int64_t>(targets, 0));
    group_by_detail::parallel_for_ranges(
        source_count, workers,
        [&](size_t begin, size_t end, size_t worker) {
          auto& counts = partial_counts[worker];
          const auto& predicate = predicates[worker]->Cast<VertexExprBase>();
          for (const auto& view : views) {
            const size_t local_begin = std::max(begin, view.begin);
            const size_t local_end = std::min(end, view.end);
            for (size_t global = local_begin; global < local_end; ++global) {
              const auto source = static_cast<vid_t>(global - view.begin);
              if (!graph.IsValidVertex(view.source_label, source) ||
                  !predicate.eval_vertex(view.source_label, source).IsTrue()) {
                continue;
              }
              const auto edges = view.edges.get_edges(source);
              for (auto it = edges.begin(); it != edges.end(); ++it) {
                ++counts[it.get_vertex()];
              }
            }
          }
        });

    ValueColumnBuilder<int64_t> key_builder;
    ValueColumnBuilder<int64_t> count_builder;
    key_builder.reserve(targets);
    count_builder.reserve(targets);
    for (size_t target = 0; target < targets; ++target) {
      int64_t count = 0;
      for (const auto& partial : partial_counts) {
        count += partial[target];
      }
      if (count != 0 && graph.IsValidVertex(target_label_, target)) {
        key_builder.push_back_opt(
            graph.GetVertexId(target_label_, target).as_int64());
        count_builder.push_back_opt(count);
      }
    }

    Context result;
    result.set(key_alias_, key_builder.finish());
    result.set(count_alias_, count_builder.finish());
    return result;
  }

 private:
  std::vector<label_t> source_labels_;
  std::vector<LabelTriplet> edge_labels_;
  Direction direction_;
  label_t target_label_;
  int key_alias_;
  int count_alias_;
  std::unique_ptr<ExprBase> predicate_;
};

struct OptionalNeighborView {
  label_t target_label;
  label_t neighbor_label;
  GenericView edges;
};

// Validate the whole condition. Extra predicates and NOT(date comparison)
// must stay in the ordinary pipeline, even if they contain a familiar date.
bool exact_date_condition(const common::Expression& expression, int alias,
                          common::Expression& predicate) {
  int start = 0;
  if (expression.operators_size() == 9) {
    const auto& e = expression.operators();
    if (!e[0].has_logical() || e[0].logical() != common::Logical::NOT ||
        !e[1].has_brace() || e[1].brace() != common::ExprOpr::LEFT_BRACE ||
        !e[2].has_logical() || e[2].logical() != common::Logical::ISNULL ||
        !e[3].has_var() || !e[3].var().has_tag() || e[3].var().has_property() ||
        e[3].var().tag().id() != alias || !e[4].has_brace() ||
        e[4].brace() != common::ExprOpr::RIGHT_BRACE || !e[5].has_logical() ||
        e[5].logical() != common::Logical::AND)
      return false;
    start = 6;
  } else if (expression.operators_size() != 3) {
    return false;
  }
  const auto& variable = expression.operators(start);
  const auto& comparison = expression.operators(start + 1);
  const auto& bound = expression.operators(start + 2);
  if (!variable.has_var() || !variable.var().has_tag() ||
      variable.var().tag().id() != alias || !variable.var().has_property() ||
      variable.var().property().item_case() != common::Property::kKey ||
      variable.var().property().key().name() != "creationDate" ||
      !comparison.has_logical() ||
      comparison.logical() != common::Logical::LT ||
      (!bound.has_to_datetime() && !bound.has_param()))
    return false;
  predicate.Clear();
  for (int i = start; i < start + 3; ++i)
    *predicate.add_operators() = expression.operators(i);
  return true;
}

// A global COLLECT followed directly by UNWIND proves both a constant list
// and equality of that list's members to the incoming rows.
bool collect_unwind_membership(const physical::PhysicalPlan& plan, int position,
                               int list, int person) {
  if (position < 2 || !plan.plan(position - 1).opr().has_unfold())
    return false;
  const auto& unfold = plan.plan(position - 1).opr().unfold();
  if (!unfold.has_alias() || unfold.alias().value() != person ||
      unfold.input_expr().operators_size() != 1)
    return false;
  const auto& input = unfold.input_expr().operators(0);
  if (!input.has_var() || !input.var().has_tag() ||
      input.var().has_property() || input.var().tag().id() != list)
    return false;
  int i = position - 2;
  if (plan.plan(i).opr().has_project()) {
    const auto& project = plan.plan(i).opr().project();
    int alias = -1;
    if (project.is_append() || project.mappings_size() != 1 ||
        !parse_identity_projection(project.mappings(0), alias) ||
        alias != list || --i < 0)
      return false;
  }
  if (!plan.plan(i).opr().has_group_by())
    return false;
  const auto& group = plan.plan(i).opr().group_by();
  if (group.mappings_size() != 0 || group.functions_size() != 1)
    return false;
  const auto& collect = group.functions(0);
  return collect.has_alias() && collect.alias().value() == list &&
         (collect.aggregate() == physical::GroupBy::AggFunc::TO_LIST ||
          collect.aggregate() == physical::GroupBy::AggFunc::TO_SET);
}

class OptionalNeighborSumAggregateOpr : public IOperator {
 public:
  OptionalNeighborSumAggregateOpr(
      int input_alias, int sum_alias, std::vector<LabelTriplet> edge_labels,
      std::unique_ptr<ExprBase> predicate,
      std::vector<std::unique_ptr<ProjectExprBuilderBase>> key_builders,
      std::vector<std::unique_ptr<ProjectExprBuilderBase>>
          fallback_key_builders)
      : input_alias_(input_alias),
        sum_alias_(sum_alias),
        edge_labels_(std::move(edge_labels)),
        predicate_(std::move(predicate)),
        key_builders_(std::move(key_builders)),
        fallback_key_builders_(std::move(fallback_key_builders)) {}

  std::string get_operator_name() const override {
    return "OptionalNeighborSumAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&& ctx,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    const auto input_vertices =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(input_alias_));
    if (input_vertices == nullptr || input_vertices->size() != ctx.row_num()) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_INTERNAL_ERROR,
          "OptionalNeighborSumAggregateOpr requires a vertex input column"));
    }

    // The fused plan groups by the input vertex and values derived solely from
    // that vertex. Preserve GROUP BY semantics if an upstream plan emits the
    // same vertex more than once, while scanning its neighbors only once.
    std::unordered_map<int64_t, size_t> group_by_vertex;
    std::vector<size_t> representative_rows;
    std::vector<int64_t> multiplicities;
    representative_rows.reserve(ctx.row_num());
    multiplicities.reserve(ctx.row_num());
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      const bool missing =
          input_vertices->is_optional() && !input_vertices->has_value(row);
      const auto key = missing ? std::numeric_limits<int64_t>::min()
                               : encode_unique_vertex_id(
                                     input_vertices->get_vertex(row).label(),
                                     input_vertices->get_vertex(row).vid());
      const auto [it, inserted] =
          group_by_vertex.emplace(key, representative_rows.size());
      if (inserted) {
        representative_rows.push_back(row);
        multiplicities.push_back(1);
      } else {
        ++multiplicities[it->second];
      }
    }
    Context grouped_ctx(ctx);
    grouped_ctx.reshuffle(representative_rows);
    const auto grouped_vertices =
        std::dynamic_pointer_cast<IVertexColumn>(grouped_ctx.get(input_alias_));

    Context result;
    for (size_t i = 0; i < key_builders_.size(); ++i) {
      auto expr =
          key_builders_[i] == nullptr
              ? fallback_key_builders_[i]->build(graph_interface, params)
              : key_builders_[i]->build(graph_interface, params);
      auto column = expr->evaluate(grouped_ctx);
      if (column == nullptr && key_builders_[i] != nullptr) {
        column =
            fallback_key_builders_[i]->build(graph_interface, params)
                ->evaluate(grouped_ctx);
      }
      if (column == nullptr) {
        RETURN_ERROR(neug::Status(
            neug::StatusCode::ERR_INTERNAL_ERROR,
            "OptionalNeighborSumAggregateOpr failed to evaluate a group key"));
      }
      result.set(key_builders_[i] == nullptr
                     ? fallback_key_builders_[i]->alias()
                     : key_builders_[i]->alias(),
                 std::move(column));
    }

    std::vector<OptionalNeighborView> views;
    views.reserve(edge_labels_.size());
    for (const auto& label : edge_labels_) {
      views.push_back(
          {label.dst_label, label.src_label,
           graph.GetGenericIncomingGraphView(
               label.dst_label, label.src_label, label.edge_label)});
    }

    const size_t rows = grouped_ctx.row_num();
    const size_t workers = query_worker_count(params, rows);
    std::vector<std::unique_ptr<BindedExprBase>> predicates;
    predicates.reserve(workers);
    for (size_t worker = 0; worker < workers; ++worker) {
      predicates.emplace_back(predicate_->bind(&graph_interface, params));
    }
    std::vector<int64_t> sums(rows, 0);
    group_by_detail::parallel_for_ranges(
        rows, workers, [&](size_t begin, size_t end, size_t worker) {
          const auto& predicate = predicates[worker]->Cast<VertexExprBase>();
          for (size_t row = begin; row < end; ++row) {
            if (grouped_vertices->is_optional() &&
                !grouped_vertices->has_value(row))
              continue;
            const auto target = grouped_vertices->get_vertex(row);
            int64_t sum = 0;
            for (const auto& view : views) {
              if (view.target_label != target.label()) {
                continue;
              }
              const auto edges = view.edges.get_edges(target.vid());
              for (auto it = edges.begin(); it != edges.end(); ++it) {
                if (predicate
                        .eval_vertex(view.neighbor_label, it.get_vertex())
                        .IsTrue()) {
                  ++sum;
                }
              }
            }
            sums[row] = sum * multiplicities[row];
          }
        });

    ValueColumnBuilder<int64_t> sum_builder;
    sum_builder.reserve(rows);
    for (const auto sum : sums) {
      sum_builder.push_back_opt(sum);
    }
    result.set(sum_alias_, sum_builder.finish());
    return result;
  }

 private:
  int input_alias_;
  int sum_alias_;
  std::vector<LabelTriplet> edge_labels_;
  std::unique_ptr<ExprBase> predicate_;
  std::vector<std::unique_ptr<ProjectExprBuilderBase>> key_builders_;
  std::vector<std::unique_ptr<ProjectExprBuilderBase>>
      fallback_key_builders_;
};

struct CreatorLikesJoinShape {
  int person_alias;
  int message_alias;
  int liker_alias;
  label_t person_label;
  std::vector<LabelTriplet> creator_labels;
  std::vector<LabelTriplet> like_labels;
};

// Recognize one side of BI13's optional two-hop expansion:
//
//   input PERSON <-[:HASCREATOR]- COMMENT|POST <-[:LIKES]- liker PERSON
//
// GOpt lowers OPTIONAL MATCH to a LEFT JOIN whose right child starts with a
// DEDUP of the correlated PERSON. Validate labels, directions, and aliases
// here; the aggregate builder below separately validates both CASE/SUM stages.
bool parse_creator_likes_join(const Schema& schema,
                              const physical::PhysicalOpr& plan_op,
                              CreatorLikesJoinShape& shape) {
  if (!plan_op.opr().has_join()) {
    return false;
  }
  const auto& join = plan_op.opr().join();
  if (join.join_kind() != physical::Join::LEFT_OUTER ||
      join.left_keys_size() != 1 || join.right_keys_size() != 1 ||
      !join.left_keys(0).has_tag() || !join.right_keys(0).has_tag() ||
      join.left_keys(0).has_property() ||
      join.right_keys(0).has_property() ||
      join.left_keys(0).tag().id() != join.right_keys(0).tag().id() ||
      join.left_plan().plan_size() != 0 ||
      join.right_plan().plan_size() != 3) {
    return false;
  }
  const int person_alias = join.left_keys(0).tag().id();
  const auto& dedup = join.right_plan().plan(0).opr();
  const auto& creator_op = join.right_plan().plan(1);
  const auto& likes_op = join.right_plan().plan(2);
  if (!dedup.has_dedup() || dedup.dedup().keys_size() != 1 ||
      !dedup.dedup().keys(0).has_tag() ||
      dedup.dedup().keys(0).has_property() ||
      dedup.dedup().keys(0).tag().id() != person_alias ||
      !creator_op.opr().has_edge() || creator_op.meta_data_size() != 1 ||
      !likes_op.opr().has_edge() || likes_op.meta_data_size() != 1) {
    return false;
  }
  const auto& creator = creator_op.opr().edge();
  const auto& likes = likes_op.opr().edge();
  if (!creator.has_v_tag() || !creator.has_alias() ||
      creator.v_tag().value() != person_alias ||
      creator.direction() != physical::EdgeExpand::IN ||
      !is_plain_query_params(creator.params()) || !likes.has_v_tag() ||
      !likes.has_alias() || likes.v_tag().value() != creator.alias().value() ||
      likes.direction() != physical::EdgeExpand::IN ||
      !is_plain_query_params(likes.params())) {
    return false;
  }

  const auto creator_labels = parse_label_triplets(creator_op.meta_data(0));
  const auto like_labels = parse_label_triplets(likes_op.meta_data(0));
  if (creator_labels.size() != 2 || like_labels.size() != 2) {
    return false;
  }
  std::set<label_t> message_labels;
  std::set<label_t> liked_message_labels;
  std::optional<label_t> person_label;
  for (const auto& label : creator_labels) {
    if (schema.get_edge_label_name(label.edge_label) != "HASCREATOR" ||
        (schema.get_vertex_label_name(label.src_label) != "COMMENT" &&
         schema.get_vertex_label_name(label.src_label) != "POST") ||
        schema.get_vertex_label_name(label.dst_label) != "PERSON") {
      return false;
    }
    if (person_label.has_value() && *person_label != label.dst_label) {
      return false;
    }
    person_label = label.dst_label;
    message_labels.insert(label.src_label);
  }
  for (const auto& label : like_labels) {
    if (!person_label.has_value() ||
        schema.get_edge_label_name(label.edge_label) != "LIKES" ||
        label.src_label != *person_label ||
        (schema.get_vertex_label_name(label.dst_label) != "COMMENT" &&
         schema.get_vertex_label_name(label.dst_label) != "POST")) {
      return false;
    }
    liked_message_labels.insert(label.dst_label);
  }
  if (message_labels != liked_message_labels ||
      message_labels.size() != 2) {
    return false;
  }

  shape = {person_alias, creator.alias().value(), likes.alias().value(),
           *person_label, creator_labels, like_labels};
  return true;
}

bool parse_zero_one_case(const physical::Project_ExprAlias& mapping,
                         const common::Case*& case_expr) {
  if (!mapping.has_alias() || !mapping.has_expr() ||
      mapping.expr().operators_size() != 1 ||
      !mapping.expr().operators(0).has_case_()) {
    return false;
  }
  const auto& candidate = mapping.expr().operators(0).case_();
  if (candidate.when_then_expressions_size() != 1) {
    return false;
  }
  const auto& then_expr =
      candidate.when_then_expressions(0).then_result_expression();
  const auto& else_expr = candidate.else_result_expression();
  if (then_expr.operators_size() != 1 ||
      !then_expr.operators(0).has_const_() ||
      then_expr.operators(0).const_().item_case() != common::Value::kI64 ||
      then_expr.operators(0).const_().i64() != 1 ||
      else_expr.operators_size() != 1 ||
      !else_expr.operators(0).has_const_() ||
      else_expr.operators(0).const_().item_case() != common::Value::kI64 ||
      else_expr.operators(0).const_().i64() != 0) {
    return false;
  }
  case_expr = &candidate;
  return true;
}

bool parse_identity_project(const physical::Project& project,
                            const std::set<int>& expected_aliases) {
  if (project.is_append() ||
      project.mappings_size() != static_cast<int>(expected_aliases.size())) {
    return false;
  }
  std::set<int> aliases;
  for (const auto& mapping : project.mappings()) {
    int input_alias = -1;
    int output_alias = -1;
    if (!parse_variable_projection(mapping, input_alias, output_alias) ||
        input_alias != output_alias) {
      return false;
    }
    aliases.insert(output_alias);
  }
  return aliases == expected_aliases;
}

size_t creator_likes_worker_count(const ParamsMap& params,
                                  size_t row_count) {
  if (row_count < 2) {
    return 1;
  }
  const auto threads = params.find(kInternalNumThreadsParam);
  if (threads == params.end()) {
    return 1;
  }
  const auto requested =
      static_cast<size_t>(std::max(1, threads->second.GetValue<int32_t>()));
  return std::min(requested, row_count);
}

struct CreatorLikesView {
  GenericView creators;
  GenericView likes;
};

class OptionalCreatorLikesAggregateOpr : public IOperator {
 public:
  OptionalCreatorLikesAggregateOpr(
      int person_alias, int zombie_like_count_alias,
      int total_like_count_alias, label_t person_label,
      std::vector<LabelTriplet> creator_labels,
      std::vector<LabelTriplet> like_labels,
      std::unique_ptr<ExprBase> eligible_liker_predicate)
      : person_alias_(person_alias),
        zombie_like_count_alias_(zombie_like_count_alias),
        total_like_count_alias_(total_like_count_alias),
        person_label_(person_label),
        creator_labels_(std::move(creator_labels)),
        like_labels_(std::move(like_labels)),
        eligible_liker_predicate_(std::move(eligible_liker_predicate)) {}

  std::string get_operator_name() const override {
    return "OptionalCreatorLikesAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap& params, Context&& ctx,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    const auto input_vertices =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(person_alias_));
    if (input_vertices == nullptr || input_vertices->size() != ctx.row_num()) {
      RETURN_ERROR(neug::Status(
          neug::StatusCode::ERR_INTERNAL_ERROR,
          "OptionalCreatorLikesAggregateOpr requires a vertex input column"));
    }

    std::unordered_map<int64_t, size_t> group_by_person;
    std::vector<size_t> representative_rows;
    std::vector<int64_t> multiplicities;
    representative_rows.reserve(ctx.row_num());
    multiplicities.reserve(ctx.row_num());
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      if (input_vertices->is_optional() &&
          !input_vertices->has_value(row)) {
        RETURN_ERROR(neug::Status(
            neug::StatusCode::ERR_INTERNAL_ERROR,
            "OptionalCreatorLikesAggregateOpr does not accept null inputs"));
      }
      const auto vertex = input_vertices->get_vertex(row);
      const auto [it, inserted] = group_by_person.emplace(
          encode_unique_vertex_id(vertex.label(), vertex.vid()),
          representative_rows.size());
      if (inserted) {
        representative_rows.push_back(row);
        multiplicities.push_back(1);
      } else {
        ++multiplicities[it->second];
      }
    }

    // `zombies` is produced by COLLECT(zombie) immediately before UNWIND, so
    // the set of PERSON ids in the input is exactly the membership set used
    // by `likerZombie IN zombies`. Keep one representative row per PERSON.
    // Multiplicity is retained for the first SUM in case an equivalent plan
    // reaches this operator with duplicate UNWIND rows.
    Context grouped_ctx(ctx);
    grouped_ctx.reshuffle(representative_rows);
    const auto grouped_vertices =
        std::dynamic_pointer_cast<IVertexColumn>(
            grouped_ctx.get(person_alias_));
    std::unordered_set<vid_t> zombies;
    zombies.reserve(grouped_ctx.row_num());
    for (size_t row = 0; row < grouped_ctx.row_num(); ++row) {
      const auto vertex = grouped_vertices->get_vertex(row);
      if (vertex.label() == person_label_)
        zombies.insert(vertex.vid());
    }

    std::unordered_map<label_t, LabelTriplet> likes_by_message;
    for (const auto& label : like_labels_) {
      likes_by_message.emplace(label.dst_label, label);
    }
    std::vector<CreatorLikesView> views;
    views.reserve(creator_labels_.size());
    for (const auto& creator : creator_labels_) {
      const auto like = likes_by_message.at(creator.src_label);
      views.push_back(
          {graph.GetGenericIncomingGraphView(
               creator.dst_label, creator.src_label, creator.edge_label),
           graph.GetGenericIncomingGraphView(
               like.dst_label, like.src_label, like.edge_label)});
    }

    const size_t rows = grouped_ctx.row_num();
    const size_t workers = creator_likes_worker_count(params, rows);
    std::vector<std::unique_ptr<BindedExprBase>> predicates;
    predicates.reserve(workers);
    for (size_t worker = 0; worker < workers; ++worker) {
      predicates.emplace_back(
          eligible_liker_predicate_->bind(&graph_interface, params));
    }
    std::vector<int64_t> zombie_like_counts(rows, 0);
    std::vector<int64_t> total_like_counts(rows, 0);
    group_by_detail::parallel_for_ranges(
        rows, workers, [&](size_t begin, size_t end, size_t worker) {
          const auto& predicate =
              predicates[worker]->Cast<VertexExprBase>();
          for (size_t row = begin; row < end; ++row) {
            const auto input = grouped_vertices->get_vertex(row);
            if (input.label() != person_label_)
              continue;
            const auto zombie = input.vid();
            int64_t zombie_likes = 0;
            int64_t total_likes = 0;
            // The original plan traverses HASCREATOR/LIKES twice. Both SUMs
            // consume the same like edges, so count set membership and the
            // creationDate predicate together during one adjacency scan.
            for (const auto& view : views) {
              const auto messages = view.creators.get_edges(zombie);
              for (auto message = messages.begin();
                   message != messages.end(); ++message) {
                const auto likes =
                    view.likes.get_edges(message.get_vertex());
                for (auto like = likes.begin(); like != likes.end(); ++like) {
                  const auto liker = like.get_vertex();
                  if (zombies.contains(liker)) {
                    ++zombie_likes;
                  }
                  if (predicate.eval_vertex(person_label_, liker).IsTrue()) {
                    ++total_likes;
                  }
                }
              }
            }
            zombie_like_counts[row] =
                zombie_likes * multiplicities[row];
            total_like_counts[row] = total_likes;
          }
        });

    ValueColumnBuilder<int64_t> zombie_count_builder;
    ValueColumnBuilder<int64_t> total_count_builder;
    zombie_count_builder.reserve(rows);
    total_count_builder.reserve(rows);
    for (size_t row = 0; row < rows; ++row) {
      zombie_count_builder.push_back_opt(zombie_like_counts[row]);
      total_count_builder.push_back_opt(total_like_counts[row]);
    }

    Context result;
    result.set(person_alias_, grouped_ctx.get(person_alias_));
    result.set(zombie_like_count_alias_, zombie_count_builder.finish());
    result.set(total_like_count_alias_, total_count_builder.finish());
    return result;
  }

 private:
  int person_alias_;
  int zombie_like_count_alias_;
  int total_like_count_alias_;
  label_t person_label_;
  std::vector<LabelTriplet> creator_labels_;
  std::vector<LabelTriplet> like_labels_;
  std::unique_ptr<ExprBase> eligible_liker_predicate_;
};

}  // namespace

neug::result<OpBuildResultT> DirectDegreeAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  const int vertex_offset = has_get_v_ ? 1 : 0;
  const int project_idx = op_idx + 2 + vertex_offset;
  const int group_idx = project_idx + 1;
  if (group_idx >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& edge = plan.plan(op_idx + 1).opr().edge();
  const auto& project = plan.plan(project_idx).opr().project();
  const auto& group = plan.plan(group_idx).opr().group_by();
  if (scan.scan_opt() != physical::Scan_ScanOpt_VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params()) || !edge.has_v_tag() ||
      edge.v_tag().value() != scan.alias().value() || edge.is_optional() ||
      !is_plain_query_params(edge.params()) ||
      edge.direction() == physical::EdgeExpand_Direction_BOTH ||
      project.is_append() || project.mappings_size() != 2 ||
      group.mappings_size() != 1 || group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto scan_labels = parse_tables(scan.params());
  const auto edge_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  if (scan_labels.size() != 1 || edge_labels.size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int vertex_alias = -1;
  label_t vertex_label = 0;
  if (has_get_v_) {
    const auto& vertex = plan.plan(op_idx + 2).opr().vertex();
    const auto vertex_labels = parse_tables(vertex.params());
    if (!vertex.has_alias() || vertex_labels.size() != 1 ||
        !is_plain_query_params(vertex.params()) ||
        edge.expand_opt() != physical::EdgeExpand_ExpandOpt_EDGE) {
      return std::make_pair(nullptr, ContextMeta());
    }
    const int edge_alias = edge.has_alias() ? edge.alias().value() : -1;
    if (vertex.has_tag() && vertex.tag().value() != edge_alias) {
      return std::make_pair(nullptr, ContextMeta());
    }
    vertex_alias = vertex.alias().value();
    vertex_label = vertex_labels.front();
  } else if (edge.expand_opt() != physical::EdgeExpand_ExpandOpt_VERTEX ||
             !edge.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int property_mapping = -1;
  int variable_mapping = -1;
  int target_input_alias = -1;
  int key_project_alias = -1;
  int neighbor_input_alias = -1;
  int neighbor_project_alias = -1;
  std::string property_name;
  for (int i = 0; i < project.mappings_size(); ++i) {
    int input_alias = -1;
    int output_alias = -1;
    std::string name;
    if (parse_property_projection(project.mappings(i), input_alias,
                                  output_alias, name)) {
      property_mapping = i;
      target_input_alias = input_alias;
      key_project_alias = output_alias;
      property_name = std::move(name);
    } else if (parse_variable_projection(project.mappings(i), input_alias,
                                         output_alias)) {
      variable_mapping = i;
      neighbor_input_alias = input_alias;
      neighbor_project_alias = output_alias;
    }
  }
  if (property_mapping < 0 || variable_mapping < 0 ||
      property_mapping == variable_mapping) {
    return std::make_pair(nullptr, ContextMeta());
  }

  label_t target_label = 0;
  label_t neighbor_label = 0;
  const int scan_alias = scan.alias().value();
  bool target_on_scan = false;
  if (target_input_alias == scan_alias) {
    target_on_scan = true;
    target_label = scan_labels.front();
    neighbor_label = has_get_v_ ? vertex_label : 0;
    const int expected_neighbor_alias =
        has_get_v_ ? vertex_alias : edge.alias().value();
    if (neighbor_input_alias != expected_neighbor_alias) {
      return std::make_pair(nullptr, ContextMeta());
    }
  } else if (has_get_v_ && target_input_alias == vertex_alias &&
             neighbor_input_alias == scan_alias) {
    target_label = vertex_label;
    neighbor_label = scan_labels.front();
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& label = edge_labels.front();
  const bool target_is_src =
      target_on_scan
          ? edge.direction() == physical::EdgeExpand_Direction_OUT
          : edge.direction() == physical::EdgeExpand_Direction_IN;
  if (!has_get_v_) {
    neighbor_label = target_is_src ? label.dst_label : label.src_label;
  }
  if ((target_is_src &&
       (label.src_label != target_label ||
        label.dst_label != neighbor_label)) ||
      (!target_is_src &&
       (label.dst_label != target_label ||
        label.src_label != neighbor_label))) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const bool scan_is_src = target_on_scan ? target_is_src : !target_is_src;
  const auto expected_direction =
      scan_is_src ? physical::EdgeExpand_Direction_OUT
                  : physical::EdgeExpand_Direction_IN;
  if (edge.direction() != expected_direction) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if (has_get_v_) {
    const auto& vertex = plan.plan(op_idx + 2).opr().vertex();
    const auto expected_opt = scan_is_src ? physical::GetV_VOpt_END
                                          : physical::GetV_VOpt_START;
    if (vertex.opt() != expected_opt) {
      return std::make_pair(nullptr, ContextMeta());
    }
  }

  const auto& keys = schema.get_vertex_primary_key(target_label);
  if (keys.size() != 1 || std::get<0>(keys.front()) != DataType::INT64 ||
      schema.get_vertex_primary_key_name(target_label) != property_name) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& group_key = group.mappings(0);
  const auto& count = group.functions(0);
  if (!group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      group_key.key().tag().id() != key_project_alias ||
      count.aggregate() != physical::GroupBy_AggFunc_Aggregate_COUNT ||
      count.vars_size() != 1 || !count.vars(0).has_tag() ||
      count.vars(0).has_property() ||
      count.vars(0).tag().id() != neighbor_project_alias ||
      !count.has_alias() || !load_targets_label(plan, group_idx, target_label)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const int key_alias = group_key.alias().value();
  const int count_alias = count.alias().value();
  ContextMeta meta;
  meta.set(key_alias, DataType::INT64);
  meta.set(count_alias, DataType::INT64);
  return std::make_pair(
      std::make_unique<DirectDegreeAggregateOpr>(label, target_is_src,
                                                 key_alias, count_alias),
      std::move(meta));
}

neug::result<OpBuildResultT> CreatorLikesAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  constexpr int kGroupOffset = 5;
  if (op_idx + kGroupOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& likes = plan.plan(op_idx + 1).opr().edge();
  const auto& liker = plan.plan(op_idx + 2).opr().vertex();
  const auto& creators = plan.plan(op_idx + 3).opr().edge();
  const auto& project = plan.plan(op_idx + 4).opr().project();
  const auto& group = plan.plan(op_idx + kGroupOffset).opr().group_by();
  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params()) || !likes.has_v_tag() ||
      likes.v_tag().value() != scan.alias().value() || likes.is_optional() ||
      likes.direction() != physical::EdgeExpand::IN ||
      likes.expand_opt() != physical::EdgeExpand::EDGE ||
      !is_plain_query_params(likes.params()) || !liker.has_alias() ||
      liker.opt() != physical::GetV::START ||
      !is_plain_query_params(liker.params()) || !creators.has_v_tag() ||
      creators.v_tag().value() != scan.alias().value() ||
      creators.is_optional() ||
      creators.direction() != physical::EdgeExpand::OUT ||
      creators.expand_opt() != physical::EdgeExpand::VERTEX ||
      !creators.has_alias() || !is_plain_query_params(creators.params()) ||
      project.is_append() || project.mappings_size() != 2 ||
      group.mappings_size() != 1 || group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int likes_alias = likes.has_alias() ? likes.alias().value() : -1;
  if (liker.has_tag() && liker.tag().value() != likes_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto scan_labels = parse_tables(scan.params());
  const auto liker_labels = parse_tables(liker.params());
  const auto like_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  const auto creator_labels =
      parse_label_triplets(plan.plan(op_idx + 3).meta_data(0));
  if (scan_labels.size() < 2 || liker_labels.size() != 1 ||
      like_labels.size() != scan_labels.size() ||
      creator_labels.size() != scan_labels.size()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const label_t creator_label = liker_labels.front();
  std::unordered_set<label_t> messages(scan_labels.begin(), scan_labels.end());
  std::unordered_set<label_t> like_messages;
  std::unordered_set<label_t> creator_messages;
  for (const auto& label : like_labels) {
    if (label.src_label != creator_label ||
        messages.find(label.dst_label) == messages.end()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    like_messages.insert(label.dst_label);
  }
  for (const auto& label : creator_labels) {
    if (label.dst_label != creator_label ||
        messages.find(label.src_label) == messages.end()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    creator_messages.insert(label.src_label);
  }
  if (like_messages != messages || creator_messages != messages) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int property_input_alias = -1;
  int key_project_alias = -1;
  int variable_input_alias = -1;
  int variable_project_alias = -1;
  std::string property_name;
  bool found_property = false;
  bool found_variable = false;
  for (const auto& mapping : project.mappings()) {
    int input_alias = -1;
    int output_alias = -1;
    std::string name;
    if (parse_property_projection(mapping, input_alias, output_alias, name)) {
      found_property = true;
      property_input_alias = input_alias;
      key_project_alias = output_alias;
      property_name = std::move(name);
    } else if (parse_variable_projection(mapping, input_alias, output_alias)) {
      found_variable = true;
      variable_input_alias = input_alias;
      variable_project_alias = output_alias;
    }
  }
  if (!found_property || !found_variable ||
      property_input_alias != creators.alias().value() ||
      variable_input_alias != liker.alias().value()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& keys = schema.get_vertex_primary_key(creator_label);
  const auto& group_key = group.mappings(0);
  const auto& count = group.functions(0);
  if (keys.size() != 1 || std::get<0>(keys.front()) != DataType::INT64 ||
      schema.get_vertex_primary_key_name(creator_label) != property_name ||
      !group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      group_key.key().tag().id() != key_project_alias ||
      count.aggregate() != physical::GroupBy::AggFunc::COUNT ||
      count.vars_size() != 1 || !count.vars(0).has_tag() ||
      count.vars(0).has_property() ||
      count.vars(0).tag().id() != variable_project_alias ||
      !count.has_alias() ||
      !load_targets_label(plan, op_idx + kGroupOffset, creator_label)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const int key_alias = group_key.alias().value();
  const int count_alias = count.alias().value();
  ContextMeta meta;
  meta.set(key_alias, DataType::INT64);
  meta.set(count_alias, DataType::INT64);
  return std::make_pair(
      std::make_unique<CreatorLikesAggregateOpr>(
          like_labels, creator_labels, creator_label, key_alias, count_alias),
      std::move(meta));
}

neug::result<OpBuildResultT> FusedCreatorLikesFillOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  constexpr int kLikesOffset = 1;
  constexpr int kCreatorsOffset = 2;
  constexpr int kSourceProjectOffset = 3;
  constexpr int kGroupOffset = 4;
  constexpr int kFinalProjectOffset = 5;
  constexpr int kLoadOffset = 6;
  if (op_idx + kLoadOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& likes = plan.plan(op_idx + kLikesOffset).opr().edge();
  const auto& creators = plan.plan(op_idx + kCreatorsOffset).opr().edge();
  const auto& source_project =
      plan.plan(op_idx + kSourceProjectOffset).opr().project();
  const auto& group = plan.plan(op_idx + kGroupOffset).opr().group_by();
  const auto& final_project =
      plan.plan(op_idx + kFinalProjectOffset).opr().project();
  const auto& load = plan.plan(op_idx + kLoadOffset).opr().load_vertex();

  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params()) || !likes.has_v_tag() ||
      likes.v_tag().value() != scan.alias().value() || likes.is_optional() ||
      likes.direction() != physical::EdgeExpand::IN ||
      likes.expand_opt() != physical::EdgeExpand::VERTEX ||
      !likes.has_alias() || !is_plain_query_params(likes.params()) ||
      !creators.has_v_tag() ||
      creators.v_tag().value() != scan.alias().value() ||
      creators.is_optional() ||
      creators.direction() != physical::EdgeExpand::OUT ||
      creators.expand_opt() != physical::EdgeExpand::VERTEX ||
      !creators.has_alias() || !is_plain_query_params(creators.params()) ||
      source_project.is_append() || source_project.mappings_size() != 2 ||
      group.mappings_size() != 1 || group.functions_size() != 1 ||
      final_project.is_append() || final_project.mappings_size() != 2 ||
      !load.is_create_index() || !load.vertex_type().has_id() ||
      load.property_mappings_size() != 2) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto scan_labels = parse_tables(scan.params());
  const auto like_labels =
      parse_label_triplets(plan.plan(op_idx + kLikesOffset).meta_data(0));
  const auto creator_labels =
      parse_label_triplets(plan.plan(op_idx + kCreatorsOffset).meta_data(0));
  if (scan_labels.size() < 2 || like_labels.size() != scan_labels.size() ||
      creator_labels.size() != scan_labels.size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const label_t creator_label = load.vertex_type().id();
  std::unordered_set<label_t> messages(scan_labels.begin(), scan_labels.end());
  std::unordered_set<label_t> like_messages;
  std::unordered_set<label_t> creator_messages;
  for (const auto& label : like_labels) {
    if (label.src_label != creator_label ||
        !messages.contains(label.dst_label)) {
      return std::make_pair(nullptr, ContextMeta());
    }
    like_messages.insert(label.dst_label);
  }
  for (const auto& label : creator_labels) {
    if (label.dst_label != creator_label ||
        !messages.contains(label.src_label)) {
      return std::make_pair(nullptr, ContextMeta());
    }
    creator_messages.insert(label.src_label);
  }
  if (like_messages != messages || creator_messages != messages) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int key_project_alias = -1;
  int count_project_alias = -1;
  std::string key_property_name;
  bool found_key = false;
  bool found_count_input = false;
  for (const auto& mapping : source_project.mappings()) {
    int input_alias = -1;
    int output_alias = -1;
    std::string property_name;
    if (parse_property_projection(mapping, input_alias, output_alias,
                                  property_name)) {
      if (found_key || input_alias != creators.alias().value()) {
        return std::make_pair(nullptr, ContextMeta());
      }
      found_key = true;
      key_project_alias = output_alias;
      key_property_name = std::move(property_name);
    } else if (parse_variable_projection(mapping, input_alias,
                                         output_alias)) {
      if (found_count_input || input_alias != scan.alias().value()) {
        return std::make_pair(nullptr, ContextMeta());
      }
      found_count_input = true;
      count_project_alias = output_alias;
    } else {
      return std::make_pair(nullptr, ContextMeta());
    }
  }
  if (!found_key || !found_count_input ||
      key_property_name != schema.get_vertex_primary_key_name(creator_label)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& group_key = group.mappings(0);
  const auto& count = group.functions(0);
  if (!group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      group_key.key().tag().id() != key_project_alias ||
      count.aggregate() != physical::GroupBy::AggFunc::COUNT ||
      count.vars_size() != 1 || !count.vars(0).has_tag() ||
      count.vars(0).has_property() ||
      count.vars(0).tag().id() != count_project_alias || !count.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int key_alias = group_key.alias().value();
  const int count_alias = count.alias().value();
  int identity_alias0 = -1;
  int identity_alias1 = -1;
  if (!parse_identity_projection(final_project.mappings(0), identity_alias0) ||
      !parse_identity_projection(final_project.mappings(1), identity_alias1) ||
      std::set<int>{identity_alias0, identity_alias1} !=
          std::set<int>{key_alias, count_alias}) {
    return std::make_pair(nullptr, ContextMeta());
  }

  std::string load_property0;
  std::string load_property1;
  int load_alias0 = -1;
  int load_alias1 = -1;
  if (!parse_load_mapping(load.property_mappings(0), load_property0,
                          load_alias0) ||
      !parse_load_mapping(load.property_mappings(1), load_property1,
                          load_alias1)) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& primary_key_name =
      schema.get_vertex_primary_key_name(creator_label);
  std::string fill_property_name;
  if (load_property0 == primary_key_name && load_alias0 == key_alias &&
      load_alias1 == count_alias) {
    fill_property_name = load_property1;
  } else if (load_property1 == primary_key_name &&
             load_alias1 == key_alias && load_alias0 == count_alias) {
    fill_property_name = load_property0;
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto property_names =
      schema.get_vertex_property_names(creator_label);
  const auto property_types = schema.get_vertex_properties_id(creator_label);
  const auto property_it =
      std::find(property_names.begin(), property_names.end(),
                fill_property_name);
  if (property_it == property_names.end()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto fill_property_id =
      static_cast<int32_t>(std::distance(property_names.begin(), property_it));
  if (static_cast<size_t>(fill_property_id) >= property_types.size() ||
      property_types[fill_property_id] != DataTypeId::kInt64) {
    return std::make_pair(nullptr, ContextMeta());
  }

  ContextMeta meta;
  meta.set(key_alias, DataType::INT64);
  meta.set(count_alias, DataType::INT64);
  VLOG(1) << "Fused compact HASCREATOR/LIKES aggregation and FILL write-back";
  return std::make_pair(
      std::make_unique<CreatorLikesAggregateOpr>(
          like_labels, creator_labels, creator_label, key_alias, count_alias,
          fill_property_id),
      std::move(meta));
}

neug::result<OpBuildResultT> FusedTwoHopVertexPropertyFillOprBuilder::Build(
    const Schema& schema, const ContextMeta&, const physical::PhysicalPlan& plan,
    int op_idx) {
  constexpr int kSourceEdgeOffset = 1;
  constexpr int kTargetEdgeOffset = 2;
  constexpr int kTargetVertexOffset = 3;
  constexpr int kProjectOffset = 4;
  constexpr int kLoadOffset = 5;
  if (op_idx + kLoadOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& source_edge =
      plan.plan(op_idx + kSourceEdgeOffset).opr().edge();
  const auto& target_edge =
      plan.plan(op_idx + kTargetEdgeOffset).opr().edge();
  const auto& target_vertex =
      plan.plan(op_idx + kTargetVertexOffset).opr().vertex();
  const auto& project = plan.plan(op_idx + kProjectOffset).opr().project();
  const auto& load = plan.plan(op_idx + kLoadOffset).opr().load_vertex();

  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params()) || !source_edge.has_v_tag() ||
      source_edge.v_tag().value() != scan.alias().value() ||
      source_edge.is_optional() ||
      source_edge.direction() != physical::EdgeExpand::OUT ||
      source_edge.expand_opt() != physical::EdgeExpand::VERTEX ||
      !source_edge.has_alias() ||
      !is_plain_query_params(source_edge.params()) ||
      !target_edge.has_v_tag() ||
      target_edge.v_tag().value() != scan.alias().value() ||
      target_edge.is_optional() ||
      target_edge.direction() != physical::EdgeExpand::IN ||
      target_edge.expand_opt() != physical::EdgeExpand::EDGE ||
      !is_plain_query_params(target_edge.params()) ||
      !target_vertex.has_alias() ||
      target_vertex.opt() != physical::GetV::START ||
      !is_plain_query_params(target_vertex.params()) || project.is_append() ||
      project.mappings_size() != 2 || !load.is_create_index() ||
      !load.vertex_type().has_id() || load.property_mappings_size() != 2) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int target_edge_alias =
      target_edge.has_alias() ? target_edge.alias().value() : -1;
  if (target_vertex.has_tag() &&
      target_vertex.tag().value() != target_edge_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto scan_labels = parse_tables(scan.params());
  const auto value_labels = parse_label_triplets(
      plan.plan(op_idx + kSourceEdgeOffset).meta_data(0));
  const auto target_labels = parse_label_triplets(
      plan.plan(op_idx + kTargetEdgeOffset).meta_data(0));
  const auto target_vertex_labels = parse_tables(target_vertex.params());
  if (scan_labels.size() != 1 || value_labels.size() != 1 ||
      target_labels.size() != 1 || target_vertex_labels.size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const label_t location_label = scan_labels.front();
  const auto source_path = value_labels.front();
  const auto target_path = target_labels.front();
  const label_t value_label = source_path.dst_label;
  const label_t target_label = target_vertex_labels.front();
  if (source_path.src_label != location_label ||
      target_path.src_label != target_label ||
      target_path.dst_label != location_label ||
      load.vertex_type().id() != target_label) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int key_alias = -1;
  int value_alias = -1;
  std::string projected_key_name;
  std::string source_property_name;
  for (const auto& mapping : project.mappings()) {
    int input_alias = -1;
    int output_alias = -1;
    std::string property_name;
    if (!parse_property_projection(mapping, input_alias, output_alias,
                                   property_name)) {
      return std::make_pair(nullptr, ContextMeta());
    }
    if (input_alias == target_vertex.alias().value() && key_alias < 0) {
      key_alias = output_alias;
      projected_key_name = std::move(property_name);
    } else if (input_alias == source_edge.alias().value() && value_alias < 0) {
      value_alias = output_alias;
      source_property_name = std::move(property_name);
    } else {
      return std::make_pair(nullptr, ContextMeta());
    }
  }
  const auto& primary_key_name =
      schema.get_vertex_primary_key_name(target_label);
  const auto& primary_keys = schema.get_vertex_primary_key(target_label);
  if (key_alias < 0 || value_alias < 0 ||
      projected_key_name != primary_key_name || primary_keys.size() != 1 ||
      std::get<0>(primary_keys.front()) != DataType::INT64) {
    return std::make_pair(nullptr, ContextMeta());
  }

  std::string load_property0;
  std::string load_property1;
  int load_alias0 = -1;
  int load_alias1 = -1;
  if (!parse_load_mapping(load.property_mappings(0), load_property0,
                          load_alias0) ||
      !parse_load_mapping(load.property_mappings(1), load_property1,
                          load_alias1)) {
    return std::make_pair(nullptr, ContextMeta());
  }
  std::string target_property_name;
  if (load_property0 == primary_key_name && load_alias0 == key_alias &&
      load_alias1 == value_alias) {
    target_property_name = load_property1;
  } else if (load_property1 == primary_key_name &&
             load_alias1 == key_alias && load_alias0 == value_alias) {
    target_property_name = load_property0;
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto target_property_names =
      schema.get_vertex_property_names(target_label);
  const auto target_property_types =
      schema.get_vertex_properties_id(target_label);
  const auto target_property_it =
      std::find(target_property_names.begin(), target_property_names.end(),
                target_property_name);
  if (target_property_it == target_property_names.end()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto target_property_id = static_cast<int>(
      std::distance(target_property_names.begin(), target_property_it));
  if (static_cast<size_t>(target_property_id) >=
      target_property_types.size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int source_property_id = -1;
  bool source_is_primary_key = false;
  DataTypeId source_property_type = DataTypeId::kEmpty;
  const auto& source_primary_key_name =
      schema.get_vertex_primary_key_name(value_label);
  if (source_property_name == source_primary_key_name) {
    const auto& source_primary_keys =
        schema.get_vertex_primary_key(value_label);
    if (source_primary_keys.size() != 1 ||
        std::get<0>(source_primary_keys.front()) != DataType::INT64) {
      return std::make_pair(nullptr, ContextMeta());
    }
    source_is_primary_key = true;
    source_property_type = DataTypeId::kInt64;
  } else {
    const auto source_property_names =
        schema.get_vertex_property_names(value_label);
    const auto source_property_types =
        schema.get_vertex_properties_id(value_label);
    const auto source_property_it =
        std::find(source_property_names.begin(), source_property_names.end(),
                  source_property_name);
    if (source_property_it == source_property_names.end()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    source_property_id = static_cast<int>(
        std::distance(source_property_names.begin(), source_property_it));
    if (static_cast<size_t>(source_property_id) >=
        source_property_types.size()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    source_property_type = source_property_types[source_property_id];
  }
  if (source_property_type == DataTypeId::kEmpty ||
      source_property_type != target_property_types[target_property_id]) {
    return std::make_pair(nullptr, ContextMeta());
  }

  ContextMeta meta;
  meta.set(key_alias, DataType::INT64);
  VLOG(1) << "Fused two-hop vertex property propagation and FILL write-back";
  return std::make_pair(
      std::make_unique<FusedTwoHopVertexPropertyFillOpr>(
          source_path, target_path, location_label, value_label, target_label,
          source_property_id, source_is_primary_key, target_property_id,
          key_alias),
      std::move(meta));
}

namespace {
neug::result<OpBuildResultT> build_verified_bi_interaction(
    const Schema& schema, const physical::PhysicalPlan& plan, int op_idx,
    int load_offset) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const bool complete =
      plan.plan_size() == load_offset + 1 ||
      (plan.plan_size() == load_offset + 2 &&
       plan.plan(load_offset + 1).opr().has_sink() &&
       plan.plan(load_offset + 1).opr().sink().tags_size() == 0);
  if (op_idx != 0 || !complete || !plan.plan(load_offset).opr().has_load_edge())
    return no();
  std::string property;
  BiInteractionKind kind = BiInteractionKind::kReply;
  bool reverse = false;
  for (int scenario = 1; scenario <= 4; ++scenario) {
    for (bool reversed : {false, true}) {
      const std::string target =
          "bi14_case" + std::to_string(scenario) + (reversed ? "_rev" : "_fwd");
      const bool swap_endpoints = reversed ^ (scenario == 2);
      const std::string left = swap_endpoints ? "pB" : "pA",
                        right = swap_endpoints ? "pA" : "pB";
      std::string pattern;
      if (scenario == 1)
        pattern = "(" + left +
                  ")<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:"
                  "HASCREATOR]->(" +
                  right + ")";
      if (scenario == 2)
        pattern = "(" + left +
                  ")<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:"
                  "HASCREATOR]->(" +
                  right + ")";
      if (scenario == 3)
        pattern = "(" + left + ")-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(" +
                  right + ")";
      if (scenario == 4)
        pattern = "(" + left + ")<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(" +
                  right + ")";
      const std::string source =
          "FILL KNOWS(" + target +
          ") FROM (MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON) WITH pA,pB "
          "MATCH " +
          pattern + " RETURN pA.id,pB.id,count(" + (scenario == 1 ? "c" : "m") +
          ") AS cnt)";
      if (detail::exact_fill_source(plan, source)) {
        property = target;
        kind = scenario <= 2 ? BiInteractionKind::kReply
                             : BiInteractionKind::kLike;
        reverse = reversed ^ (scenario == 2 || scenario == 4);
      }
    }
  }
  if (property.empty() || !schema.contains_vertex_label("PERSON") ||
      !schema.contains_edge_label("KNOWS") ||
      !schema.contains_vertex_label("POST") ||
      !schema.contains_vertex_label("COMMENT") ||
      !schema.contains_edge_label("HASCREATOR") ||
      !schema.contains_edge_label(kind == BiInteractionKind::kReply ? "REPLYOF"
                                                                    : "LIKES"))
    return no();
  const auto person = schema.get_vertex_label_id("PERSON"),
             knows = schema.get_edge_label_id("KNOWS");
  const auto& load = plan.plan(load_offset).opr().load_edge();
  if (!load.is_create_index() || load.property_mappings_size() != 4 ||
      load.edge_type().type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().type_name().id() != knows ||
      load.edge_type().src_type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().src_type_name().id() != person ||
      load.edge_type().dst_type_name().item_case() != common::NameOrId::kId ||
      load.edge_type().dst_type_name().id() != person)
    return no();
  std::vector<std::string> properties;
  std::vector<int> aliases;
  for (const auto& mapping : load.property_mappings()) {
    std::string name;
    int alias;
    if (!parse_load_mapping(mapping, name, alias))
      return no();
    properties.push_back(std::move(name));
    aliases.push_back(alias);
  }
  if (properties[0] != schema.get_vertex_primary_key_name(person) ||
      properties[1] != properties[0] || properties[2] != property ||
      !properties[3].starts_with("__neug_fill_state_n_rows_"))
    return no();
  const auto& final_project = plan.plan(load_offset - 1).opr();
  if (!final_project.has_project())
    return no();
  bool presence = false;
  for (const auto& mapping : final_project.project().mappings())
    if (mapping.has_alias() && mapping.alias().value() == aliases[3] &&
        mapping.expr().operators_size() == 1 &&
        mapping.expr().operators(0).has_const_() &&
        mapping.expr().operators(0).const_().item_case() ==
            common::Value::kI64 &&
        mapping.expr().operators(0).const_().i64() == 1)
      presence = true;
  if (!presence)
    return no();
  const auto names = schema.get_edge_property_names(person, person, knows);
  const auto types = schema.get_edge_properties_id(person, person, knows);
  for (size_t i = 2; i < properties.size(); ++i) {
    auto found = std::find(names.begin(), names.end(), properties[i]);
    if (found == names.end()) {
      if (i == 2)
        return no();
    } else if (types[found - names.begin()] != DataTypeId::kInt64)
      return no();
  }
  ContextMeta meta;
  for (auto alias : aliases)
    meta.set(alias, DataType::INT64);
  VLOG(1) << "Verified complete BI interaction source for " << property;
  return std::make_pair(
      std::make_unique<FusedBiKnowsInteractionFillOpr>(
          kind, reverse, std::vector<std::string>{properties[2], properties[3]},
          std::move(aliases)),
      std::move(meta));
}
}  // namespace

neug::result<OpBuildResultT> FusedBiReplyCountsFillOprBuilder::Build(
    const Schema& schema, const ContextMeta&,
    const physical::PhysicalPlan& plan, int op_idx) {
  return build_verified_bi_interaction(schema, plan, op_idx, 8);
}
neug::result<OpBuildResultT> FusedBiKnowsInteractionFillOprBuilder::Build(
    const Schema& schema, const ContextMeta&,
    const physical::PhysicalPlan& plan, int op_idx) {
  return build_verified_bi_interaction(schema, plan, op_idx, 4);
}

neug::result<OpBuildResultT> FilteredNeighborCountAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  constexpr int kGroupOffset = 3;
  if (op_idx + kGroupOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& edge = plan.plan(op_idx + 1).opr().edge();
  const auto& project = plan.plan(op_idx + 2).opr().project();
  const auto& group = plan.plan(op_idx + kGroupOffset).opr().group_by();
  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !scan.params().has_predicate() || scan.params().has_limit() ||
      scan.params().columns_size() != 0 || scan.params().is_all_columns() ||
      !scan.params().extra().empty() ||
      (scan.params().sample_ratio() != 0.0 &&
       scan.params().sample_ratio() != 1.0) ||
      !edge.has_v_tag() || edge.v_tag().value() != scan.alias().value() ||
      edge.is_optional() || !is_plain_query_params(edge.params()) ||
      edge.direction() == physical::EdgeExpand::BOTH ||
      edge.expand_opt() != physical::EdgeExpand::VERTEX || !edge.has_alias() ||
      project.is_append() || project.mappings_size() != 2 ||
      group.mappings_size() != 1 || group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto source_labels = parse_tables(scan.params());
  const auto edge_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  if (source_labels.empty() || edge_labels.size() != source_labels.size()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto direction = parse_direction(edge.direction());
  label_t target_label = 0;
  bool has_target = false;
  std::unordered_set<label_t> sources(source_labels.begin(),
                                      source_labels.end());
  std::unordered_set<label_t> covered_sources;
  for (const auto& label : edge_labels) {
    const label_t source = direction == Direction::kOut ? label.src_label
                                                        : label.dst_label;
    const label_t target = direction == Direction::kOut ? label.dst_label
                                                        : label.src_label;
    if (sources.find(source) == sources.end() ||
        (has_target && target != target_label)) {
      return std::make_pair(nullptr, ContextMeta());
    }
    target_label = target;
    has_target = true;
    covered_sources.insert(source);
  }
  if (!has_target || covered_sources != sources) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int property_input_alias = -1;
  int key_project_alias = -1;
  int variable_input_alias = -1;
  int variable_project_alias = -1;
  std::string property_name;
  bool found_property = false;
  bool found_variable = false;
  for (const auto& mapping : project.mappings()) {
    int input_alias = -1;
    int output_alias = -1;
    std::string name;
    if (parse_property_projection(mapping, input_alias, output_alias, name)) {
      found_property = true;
      property_input_alias = input_alias;
      key_project_alias = output_alias;
      property_name = std::move(name);
    } else if (parse_variable_projection(mapping, input_alias, output_alias)) {
      found_variable = true;
      variable_input_alias = input_alias;
      variable_project_alias = output_alias;
    }
  }
  if (!found_property || !found_variable ||
      property_input_alias != edge.alias().value() ||
      variable_input_alias != scan.alias().value()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& keys = schema.get_vertex_primary_key(target_label);
  const auto& group_key = group.mappings(0);
  const auto& count = group.functions(0);
  if (keys.size() != 1 || std::get<0>(keys.front()) != DataType::INT64 ||
      schema.get_vertex_primary_key_name(target_label) != property_name ||
      !group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      group_key.key().tag().id() != key_project_alias ||
      count.aggregate() != physical::GroupBy::AggFunc::COUNT ||
      count.vars_size() != 1 || !count.vars(0).has_tag() ||
      count.vars(0).has_property() ||
      count.vars(0).tag().id() != variable_project_alias ||
      !count.has_alias() ||
      !load_targets_label(plan, op_idx + kGroupOffset, target_label)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  auto predicate = parse_expression(scan.params().predicate(), ctx_meta,
                                    VarType::kVertex);
  const int key_alias = group_key.alias().value();
  const int count_alias = count.alias().value();
  ContextMeta meta;
  meta.set(key_alias, DataType::INT64);
  meta.set(count_alias, DataType::INT64);
  return std::make_pair(
      std::make_unique<FilteredNeighborCountAggregateOpr>(
          source_labels, edge_labels, direction, target_label, key_alias,
          count_alias, std::move(predicate)),
      std::move(meta));
}

neug::result<OpBuildResultT> ForkDistinctAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_FORK_DISTINCT_AGGREGATE");
  if ((disabled && std::string_view(disabled) == "1") || op_idx + 4 >= plan.plan_size()) { return no(); }
  const auto& ep = plan.plan(op_idx + (owner_first_ ? 1 : 0)); const auto& e = ep.opr().edge();
  const auto& v = plan.plan(op_idx + (owner_first_ ? 2 : 1)).opr().vertex();
  const auto& op = plan.plan(op_idx + (owner_first_ ? 0 : 2)); const auto& owner = op.opr().edge();
  const auto& project = plan.plan(op_idx + 3).opr().project();
  const auto& gp = plan.plan(op_idx + 4); const auto& group = gp.opr().group_by();
  const bool incoming = e.direction() == physical::EdgeExpand::IN;
  const bool owner_in = owner.direction() == physical::EdgeExpand::IN;
  if (!e.has_v_tag() || e.is_optional() || e.expand_opt() != physical::EdgeExpand::EDGE ||
      (!incoming && e.direction() != physical::EdgeExpand::OUT) ||
      !is_plain_query_params(e.params()) || ep.meta_data_size() != 1 ||
      !v.has_alias() || (v.has_tag() ? v.tag().value() : -1) != (e.has_alias() ? e.alias().value() : -1) ||
      v.opt() != (incoming ? physical::GetV::START : physical::GetV::END) || !v.params().has_predicate() ||
      !owner.has_v_tag() || !owner.has_alias() || owner.v_tag().value() != e.v_tag().value() ||
      owner.is_optional() || owner.expand_opt() != physical::EdgeExpand::VERTEX ||
      (!owner_in && owner.direction() != physical::EdgeExpand::OUT) ||
      !is_plain_query_params(owner.params()) || op.meta_data_size() != 1 ||
      project.is_append() || group.functions_size() != 2 || group.mappings_size() == 0 ||
      project.mappings_size() != group.mappings_size() + 2) { return no(); }
  const int input_alias = e.v_tag().value(), item_alias = v.alias().value(), owner_alias = owner.alias().value();
  if (!ctx_meta.exist(input_alias) || ctx_meta.get(input_alias).id() != DataTypeId::kVertex ||
      ctx_meta.exist(item_alias) || ctx_meta.exist(owner_alias) || item_alias == owner_alias) { return no(); }
  auto vp = v.params(); vp.clear_predicate();
  if (!is_plain_query_params(vp)) { return no(); }
  const auto labels = parse_label_triplets(ep.meta_data(0));
  const auto owner_labels = parse_label_triplets(op.meta_data(0));
  if (labels.empty() || owner_labels.size() != 1) { return no(); }
  auto source = [](const LabelTriplet& t, bool in) { return in ? t.dst_label : t.src_label; };
  auto target = [](const LabelTriplet& t, bool in) { return in ? t.src_label : t.dst_label; };
  const auto root_label = source(owner_labels.front(), owner_in), owner_label = target(owner_labels.front(), owner_in);
  std::set<label_t> targets;
  for (const auto& label : labels) {
    if (source(label, incoming) != root_label) { return no(); }
    targets.insert(target(label, incoming));
  }
  const auto tables = parse_tables(v.params());
  if (targets != std::set<label_t>(tables.begin(), tables.end())) { return no(); }
  for (const auto& expr : v.params().predicate().operators()) {
    if (expr.has_var() && expr.var().has_tag() && expr.var().tag().id() != item_alias) { return no(); }
  }
  SpecialPredicateConfig filter;
  if (!is_special_vertex_predicate(schema, tables, v.params().predicate(), filter) ||
      filter.param_type != DataTypeId::kTimestampMs || filter.ptype != SPPredicateType::kPropertyBetween) { return no(); }
  std::map<int, int> counted;
  for (const auto& func : group.functions()) {
    if (func.aggregate() != physical::GroupBy::AggFunc::COUNT_DISTINCT || func.vars_size() != 1 ||
        !func.has_alias() || !func.vars(0).has_tag() || func.vars(0).has_property() ||
        !counted.emplace(func.vars(0).tag().id(), func.alias().value()).second) { return no(); }
  }
  std::set<int> group_keys, outputs;
  std::vector<std::pair<int, int>> keys;
  for (const auto& key : group.mappings()) {
    if (!key.has_key() || !key.key().has_tag() || key.key().has_property() || !key.has_alias() ||
        !group_keys.insert(key.key().tag().id()).second || !outputs.insert(key.alias().value()).second ||
        counted.count(key.key().tag().id())) { return no(); }
    keys.emplace_back(key.key().tag().id(), key.alias().value());
  }
  int input_count = -1, item_count = -1; bool identity = false;
  std::set<std::string> properties; std::set<int> projected;
  for (const auto& mapping : project.mappings()) {
    if (!mapping.has_alias() || mapping.expr().operators_size() != 1 ||
        !mapping.expr().operators(0).has_var() || !projected.insert(mapping.alias().value()).second) { return no(); }
    const auto& var = mapping.expr().operators(0).var();
    if (!var.has_tag()) { return no(); }
    if (counted.count(mapping.alias().value())) {
      if (var.has_property()) { return no(); }
      if (var.tag().id() == input_alias && input_count < 0) { input_count = counted.at(mapping.alias().value()); }
      else if (var.tag().id() == item_alias && item_count < 0) { item_count = counted.at(mapping.alias().value()); }
      else { return no(); }
    } else {
      if (!group_keys.count(mapping.alias().value()) || var.tag().id() != owner_alias) { return no(); }
      if (!var.has_property()) { identity = true; }
      else if (var.property().has_key() && var.property().key().item_case() == common::NameOrId::kName) {
        properties.insert(var.property().key().name());
      } else { return no(); }
    }
  }
  if (input_count < 0 || item_count < 0 || !outputs.insert(input_count).second || !outputs.insert(item_count).second ||
      (!identity && (schema.get_vertex_primary_key(owner_label).size() != 1 ||
       !properties.count(schema.get_vertex_primary_key_name(owner_label))))) { return no(); }
  ContextMeta projected_meta = ctx_meta;
  projected_meta.set(item_alias, DataType::VERTEX); projected_meta.set(owner_alias, DataType::VERTEX);
  auto pb = ProjectOprBuilder().Build(schema, projected_meta, plan, op_idx + 3);
  if (!pb || !pb.value().first) { return no(); }
  ContextMeta result;
  for (const auto& meta : gp.meta_data()) { result.set(meta.alias(), parse_from_ir_data_type(meta.type())); }
  if (gp.meta_data_size() != static_cast<int>(outputs.size()) || !result.exist(input_count) || !result.exist(item_count) ||
      result.get(input_count).id() != DataTypeId::kInt64 || result.get(item_count).id() != DataTypeId::kInt64) { return no(); }
  for (const auto& key : keys) { if (!result.exist(key.second)) { return no(); } }
  VLOG(1) << "Fused filtered fork traversal and two DISTINCT counts into ForkDistinctAggregateOpr owner_first=" << owner_first_;
  return std::make_pair(std::make_unique<ForkDistinctAggregateOpr>(labels, owner_labels.front(), incoming, owner_in,
      input_alias, item_alias, owner_alias, input_count, item_count, std::move(filter),
      std::move(pb.value().first), std::move(keys)), std::move(result));
}

neug::result<OpBuildResultT> FilteredNeighborPairCountOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_NEIGHBOR_PAIR_COUNT");
  if ((disabled && std::string_view(disabled) == "1") || op_idx + 3 >= plan.plan_size()) { return no(); }
  const auto& eplan = plan.plan(op_idx);
  const auto& edge = eplan.opr().edge();
  const auto& vertex = plan.plan(op_idx + 1).opr().vertex();
  const auto& project = plan.plan(op_idx + 2).opr().project();
  const auto& last = plan.plan(op_idx + 3);
  const auto& group = last.opr().group_by();
  const bool incoming = edge.direction() == physical::EdgeExpand::IN;
  const int edge_alias = edge.has_alias() ? edge.alias().value() : -1;
  if (!edge.has_v_tag() || edge.is_optional() ||
      (!incoming && edge.direction() != physical::EdgeExpand::OUT) ||
      edge.expand_opt() != physical::EdgeExpand::EDGE ||
      !is_plain_query_params(edge.params()) || eplan.meta_data_size() != 1 ||
      !vertex.has_alias() || (vertex.has_tag() ? vertex.tag().value() : -1) != edge_alias ||
      vertex.opt() != (incoming ? physical::GetV::START : physical::GetV::END) ||
      !vertex.params().has_predicate() || project.is_append() ||
      project.mappings_size() != 3 || group.mappings_size() != 2 ||
      group.functions_size() != 1 || last.meta_data_size() != 3) { return no(); }
  auto vp = vertex.params(); vp.clear_predicate();
  const int input = edge.v_tag().value(), neighbor = vertex.alias().value();
  if (!is_plain_query_params(vp) || !ctx_meta.exist(input) ||
      ctx_meta.get(input).id() != DataTypeId::kVertex || ctx_meta.exist(neighbor) ||
      !local_scalar_vertex_filter(vertex.params().predicate(), neighbor)) { return no(); }
  const auto labels = parse_label_triplets(eplan.meta_data(0));
  if (labels.size() != 1) { return no(); }
  const auto label = labels.front();
  const auto tables = parse_tables(vertex.params());
  if (tables.size() != 1 || tables[0] != (incoming ? label.src_label : label.dst_label)) { return no(); }
  const auto& count = group.functions(0);
  if (count.aggregate() != physical::GroupBy::AggFunc::COUNT || !count.has_alias() ||
      count.vars_size() != 1 || !count.vars(0).has_tag() || count.vars(0).has_property() ||
      count.vars(0).tag().id() != input) { return no(); }
  int owner = -1; bool found_neighbor = false;
  for (const auto& key : group.mappings()) {
    if (!key.has_key() || !key.key().has_tag() || key.key().has_property() ||
        !key.has_alias() || key.alias().value() != key.key().tag().id()) { return no(); }
    const int alias = key.alias().value();
    if (alias == neighbor && !found_neighbor) { found_neighbor = true; }
    else if (owner < 0 && alias != neighbor && alias != input && ctx_meta.exist(alias) &&
             ctx_meta.get(alias).id() == DataTypeId::kVertex) { owner = alias; }
    else { return no(); }
  }
  if (owner < 0 || !found_neighbor || count.alias().value() == owner ||
      count.alias().value() == neighbor || !rollup_identities(project, {input, owner, neighbor})) { return no(); }
  auto meta = ctx_meta; meta.set(neighbor, DataType::VERTEX);
  auto predicate = parse_expression(vertex.params().predicate(), meta, VarType::kVertex);
  if (!predicate || predicate->type().id() != DataTypeId::kBoolean) { return no(); }
  ContextMeta result;
  for (const auto& m : last.meta_data()) { result.set(m.alias(), parse_from_ir_data_type(m.type())); }
  if (!result.exist(owner) || !result.exist(neighbor) || !result.exist(count.alias().value()) ||
      result.get(owner).id() != DataTypeId::kVertex || result.get(neighbor).id() != DataTypeId::kVertex ||
      result.get(count.alias().value()).id() != DataTypeId::kInt64) { return no(); }
  int output_count = count.alias().value();
  if (rollup_) {
    if (op_idx + 6 >= plan.plan_size() ||
        !rollup_identities(plan.plan(op_idx + 4).opr().project(), {owner, neighbor, output_count}) ||
        !rollup_identities(plan.plan(op_idx + 5).opr().project(), {neighbor, output_count})) { return no(); }
    const auto& last_rollup = plan.plan(op_idx + 6);
    const auto& maximum = last_rollup.opr().group_by();
    if (maximum.mappings_size() != 1 || maximum.functions_size() != 1 || last_rollup.meta_data_size() != 2) { return no(); }
    const auto& key = maximum.mappings(0); const auto& max = maximum.functions(0);
    if (!key.has_key() || !key.key().has_tag() || key.key().has_property() ||
        key.key().tag().id() != neighbor || !key.has_alias() || key.alias().value() != neighbor ||
        max.aggregate() != physical::GroupBy::AggFunc::MAX || max.vars_size() != 1 ||
        !max.vars(0).has_tag() || max.vars(0).has_property() || max.vars(0).tag().id() != output_count ||
        !max.has_alias() || max.alias().value() == neighbor) { return no(); }
    output_count = max.alias().value(); result = ContextMeta();
    for (const auto& m : last_rollup.meta_data()) { result.set(m.alias(), parse_from_ir_data_type(m.type())); }
    if (!result.exist(neighbor) || !result.exist(output_count) ||
        result.get(neighbor).id() != DataTypeId::kVertex || result.get(output_count).id() != DataTypeId::kInt64) { return no(); }
    VLOG(1) << "Fused pair COUNT and neighbor MAX rollup";
  }
  VLOG(1) << "Fused filtered expansion and pair COUNT into FilteredNeighborPairCountOpr";
  return std::make_pair(std::make_unique<FilteredNeighborPairCountOpr>(label, incoming,
      input, owner, neighbor, output_count, std::move(predicate), rollup_), std::move(result));
}

neug::result<OpBuildResultT> ThreeHopDistinctFilterOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_THREE_HOP_DISTINCT_FILTER");
  if ((disabled && std::string_view(disabled) == "1") || op_idx + 5 >= plan.plan_size()) { return no(); }
  const auto& a = plan.plan(op_idx).opr().edge();
  const auto& b = plan.plan(op_idx + 1).opr().edge();
  const auto& c = plan.plan(op_idx + 2).opr().edge();
  const auto& vertex = plan.plan(op_idx + 3).opr().vertex();
  const auto& project = plan.plan(op_idx + 4).opr().project();
  const auto& group = plan.plan(op_idx + 5).opr().group_by();
  std::vector<LabelTriplet> labels[3]; bool incoming[3];
  const physical::EdgeExpand* edges[]{&a, &b, &c};
  for (int i = 0; i < 3; ++i) {
    const auto& e = *edges[i]; incoming[i] = e.direction() == physical::EdgeExpand::IN;
    if (!e.has_v_tag() || e.is_optional() || (!incoming[i] && e.direction() != physical::EdgeExpand::OUT) ||
        !is_plain_query_params(e.params()) || plan.plan(op_idx + i).meta_data_size() != 1 ||
        e.expand_opt() != (i == 2 ? physical::EdgeExpand::EDGE : physical::EdgeExpand::VERTEX)) { return no(); }
    labels[i] = parse_label_triplets(plan.plan(op_idx + i).meta_data(0));
    if (labels[i].empty()) { return no(); }
  }
  if (!a.has_alias() || !b.has_alias() || labels[2].size() != 1 ||
      b.v_tag().value() != a.alias().value() || c.v_tag().value() != b.alias().value() ||
      !ctx_meta.exist(a.v_tag().value()) || ctx_meta.get(a.v_tag().value()).id() != DataTypeId::kVertex ||
      ctx_meta.exist(a.alias().value()) || ctx_meta.exist(b.alias().value()) ||
      a.alias().value() == b.alias().value() || !vertex.has_alias() ||
      (vertex.has_tag() ? vertex.tag().value() : -1) != (c.has_alias() ? c.alias().value() : -1) ||
      vertex.opt() != (incoming[2] ? physical::GetV::START : physical::GetV::END) ||
      !vertex.params().has_predicate() || !local_scalar_vertex_filter(vertex.params().predicate(), vertex.alias().value()) ||
      project.is_append() || group.functions_size() != 1 || group.mappings_size() == 0 ||
      project.mappings_size() != group.mappings_size() + 1) { return no(); }
  auto vp = vertex.params(); vp.clear_predicate();
  auto source = [](const LabelTriplet& t, bool in) { return in ? t.dst_label : t.src_label; };
  auto target = [](const LabelTriplet& t, bool in) { return in ? t.src_label : t.dst_label; };
  const auto tables = parse_tables(vertex.params());
  if (!is_plain_query_params(vp) || tables.size() != 1 || tables[0] != target(labels[2][0], incoming[2])) { return no(); }
  std::set<label_t> first_targets, second_sources;
  for (const auto& l : labels[0]) { first_targets.insert(target(l, incoming[0])); }
  for (const auto& l : labels[1]) {
    second_sources.insert(source(l, incoming[1]));
    if (target(l, incoming[1]) != source(labels[2][0], incoming[2])) { return no(); }
  }
  if (first_targets != second_sources) { return no(); }
  const auto& aggregate = group.functions(0);
  if (aggregate.aggregate() != physical::GroupBy::AggFunc::COUNT_DISTINCT ||
      aggregate.vars_size() != 1 || !aggregate.vars(0).has_tag() || aggregate.vars(0).has_property()) { return no(); }
  const int counted_projection = aggregate.vars(0).tag().id();
  std::set<int> key_aliases, mapped;
  for (const auto& key : group.mappings()) {
    if (!key.has_key() || !key.key().has_tag() || key.key().has_property() || !key.has_alias() ||
        !key_aliases.insert(key.key().tag().id()).second || key.key().tag().id() == counted_projection) { return no(); }
  }
  bool has_counted = false;
  for (const auto& mapping : project.mappings()) {
    if (!mapping.has_alias() || !mapped.insert(mapping.alias().value()).second ||
        mapping.expr().operators_size() != 1 || !mapping.expr().operators(0).has_var()) { return no(); }
    const auto& var = mapping.expr().operators(0).var();
    if (!var.has_tag()) { return no(); }
    if (mapping.alias().value() == counted_projection) {
      if (var.tag().id() != a.alias().value() || var.has_property()) { return no(); }
      has_counted = true;
    } else if (!key_aliases.count(mapping.alias().value()) || !ctx_meta.exist(var.tag().id())) { return no(); }
  }
  if (!has_counted) { return no(); }
  ContextMeta pred_meta = ctx_meta; pred_meta.set(vertex.alias().value(), DataType::VERTEX);
  auto predicate = parse_expression(vertex.params().predicate(), pred_meta, VarType::kVertex);
  if (!predicate || predicate->type().id() != DataTypeId::kBoolean) { return no(); }
  ContextMeta projected_meta = ctx_meta; projected_meta.set(a.alias().value(), DataType::VERTEX);
  auto pb = ProjectOprBuilder().Build(schema, projected_meta, plan, op_idx + 4);
  if (!pb || !pb.value().first) { return no(); }
  auto gb = GroupByOprBuilder().Build(schema, pb.value().second, plan, op_idx + 5);
  if (!gb || !gb.value().first) { return no(); }
  std::map<int, std::set<std::string>> source_properties;
  bool rollup_supported = true;
  for (const auto& mapping : project.mappings()) {
    if (mapping.alias().value() == counted_projection) { continue; }
    const auto& var = mapping.expr().operators(0).var();
    if (ctx_meta.get(var.tag().id()).id() != DataTypeId::kVertex ||
        (var.has_property() && var.property().item_case() != common::Property::kKey)) {
      rollup_supported = false; break;
    }
    source_properties[var.tag().id()].insert(var.has_property() ? var.property().key().name() : "");
  }
  std::vector<std::pair<int, std::set<std::string>>> key_sources;
  if (rollup_supported) { key_sources.assign(source_properties.begin(), source_properties.end()); }
  std::vector<std::pair<int, int>> key_outputs;
  for (const auto& key : group.mappings()) { key_outputs.emplace_back(key.key().tag().id(), key.alias().value()); }
  if (!aggregate.has_alias()) { return no(); }
  VLOG(1) << "Fused three-hop existential suffix before DISTINCT into ThreeHopDistinctFilterOpr";
  return std::make_pair(std::make_unique<ThreeHopDistinctFilterOpr>(
      labels[0], labels[1], labels[2][0], incoming[0], incoming[1], incoming[2],
      a.v_tag().value(), a.alias().value(), std::move(predicate),
      std::move(pb.value().first), std::move(gb.value().first),
      std::move(key_sources), std::move(key_outputs), aggregate.alias().value()), std::move(gb.value().second));
}

neug::result<OpBuildResultT> FilteredIntersectSeedOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_FILTERED_INTERSECT_SEED");
  if ((disabled && std::string_view(disabled) == "1") ||
      !ctx_meta.columns().empty() || op_idx + 3 >= plan.plan_size()) return no();
  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& edge = plan.plan(op_idx + 1).opr().edge();
  const auto& intersection = plan.plan(op_idx + 2).opr().intersect();
  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params()) || !edge.has_v_tag() ||
      edge.v_tag().value() != scan.alias().value() || !edge.has_alias() ||
      edge.alias().value() == scan.alias().value() || edge.is_optional() ||
      edge.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(edge.params()) || intersection.sub_plans_size() != 2 ||
      intersection.key() == scan.alias().value() || intersection.key() == edge.alias().value()) return no();
  const auto scan_labels = parse_tables(scan.params());
  if (scan_labels.empty()) return no();
  std::vector<LabelTriplet> labels;
  bool incoming = false;
  for (const auto& sub : intersection.sub_plans()) {
    if (sub.plan_size() != 1 || !sub.plan(0).opr().has_edge() || sub.plan(0).meta_data_size() != 1) return no();
    const auto& e = sub.plan(0).opr().edge();
    if (!e.has_v_tag() || !e.has_alias() || e.alias().value() != intersection.key() ||
        e.expand_opt() != physical::EdgeExpand::VERTEX || e.is_optional() ||
        !is_plain_query_params(e.params()) ||
        (e.direction() != physical::EdgeExpand::IN && e.direction() != physical::EdgeExpand::OUT)) return no();
    if (e.v_tag().value() == scan.alias().value()) {
      if (!labels.empty()) return no();
      incoming = e.direction() == physical::EdgeExpand::IN;
      labels = parse_label_triplets(sub.plan(0).meta_data(0));
    } else if (e.v_tag().value() != edge.alias().value()) return no();
  }
  if (labels.empty()) return no();
  for (const auto& l : labels) {
    const auto source = incoming ? l.dst_label : l.src_label;
    if (std::find(scan_labels.begin(), scan_labels.end(), source) == scan_labels.end()) return no();
  }
  const auto& condition = plan.plan(op_idx + 3).opr().select().predicate();
  if (!local_scalar_vertex_filter(condition, intersection.key())) return no();
  ContextMeta seed_meta; seed_meta.set(scan.alias().value(), DataType::VERTEX);
  auto expanded = EdgeExpandOprBuilder().Build(schema, seed_meta, plan, op_idx + 1);
  if (!expanded || !expanded.value().first) return no();
  auto intersected = IntersectOprBuilder().Build(schema, expanded.value().second, plan, op_idx + 2);
  if (!intersected || !intersected.value().first) return no();
  auto selected = SelectOprBuilder().Build(schema, intersected.value().second, plan, op_idx + 3);
  if (!selected || !selected.value().first) return no();
  physical::PhysicalPlan neighbor_plan;
  auto* neighbor_scan = neighbor_plan.add_plan()->mutable_opr()->mutable_scan();
  neighbor_scan->set_scan_opt(physical::Scan::VERTEX);
  neighbor_scan->mutable_alias()->set_value(intersection.key());
  std::set<label_t> targets;
  for (const auto& l : labels) targets.insert(incoming ? l.src_label : l.dst_label);
  for (auto label : targets) neighbor_scan->mutable_params()->add_tables()->set_id(label);
  *neighbor_scan->mutable_params()->mutable_predicate() = condition;
  auto accepted = ScanOprBuilder().Build(schema, intersected.value().second, neighbor_plan, 0);
  if (!accepted || !accepted.value().first) return no();
  std::vector<std::unique_ptr<IOperator>> tail;
  tail.push_back(std::move(expanded.value().first));
  tail.push_back(std::move(intersected.value().first));
  tail.push_back(std::move(selected.value().first));
  VLOG(1) << "Seeded triangle scan from filtered common neighbors";
  return std::make_pair(std::make_unique<FilteredIntersectSeedOpr>(
      std::move(labels), incoming, scan.alias().value(), intersection.key(), std::move(accepted.value().first),
      std::move(tail)), std::move(selected.value().second));
}

neug::result<OpBuildResultT> OptionalSuffixDistinctCountOprBuilder::Build(
    const Schema&, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_OPTIONAL_SUFFIX_DISTINCT_COUNT");
  if ((disabled && std::string_view(disabled) == "1") || op_idx + 2 >= plan.plan_size()) return no();
  const auto& join = plan.plan(op_idx).opr().join();
  const auto& project = plan.plan(op_idx + 1).opr().project();
  const auto& final = plan.plan(op_idx + 2);
  const auto& group = final.opr().group_by();
  if (join.join_kind() != physical::Join::LEFT_OUTER || join.left_plan().plan_size() != 0 ||
      join.left_keys_size() != 1 || join.right_keys_size() != 1 ||
      !join.left_keys(0).has_tag() || join.left_keys(0).has_property() ||
      !join.right_keys(0).has_tag() || join.right_keys(0).has_property() ||
      join.left_keys(0).tag().id() != join.right_keys(0).tag().id() ||
      group.functions_size() != 1 || group.mappings_size() > 1 ||
      final.meta_data_size() != group.mappings_size() + 1) return no();
  const int anchor = join.left_keys(0).tag().id();
  if (!ctx_meta.exist(anchor) || ctx_meta.get(anchor).id() != DataTypeId::kVertex) return no();
  const auto& right = join.right_plan();
  if (right.plan_size() != 5 || !right.plan(0).opr().has_dedup() ||
      !right.plan(1).opr().has_select() || !right.plan(2).opr().has_edge() ||
      !right.plan(3).opr().has_edge() || !right.plan(4).opr().has_vertex()) return no();
  const auto& dedup = right.plan(0).opr().dedup();
  if (dedup.keys_size() != 1 || !dedup.keys(0).has_tag() ||
      dedup.keys(0).has_property() || dedup.keys(0).tag().id() != anchor) return no();
  const auto& first = right.plan(2).opr().edge();
  const auto& second = right.plan(3).opr().edge();
  const auto& vertex = right.plan(4).opr().vertex();
  const bool first_in = first.direction() == physical::EdgeExpand::IN;
  const bool second_in = second.direction() == physical::EdgeExpand::IN;
  if (!first.has_v_tag() || first.v_tag().value() != anchor || !first.has_alias() ||
      first.expand_opt() != physical::EdgeExpand::VERTEX || first.is_optional() ||
      (!first_in && first.direction() != physical::EdgeExpand::OUT) ||
      !second.has_v_tag() || second.v_tag().value() != first.alias().value() ||
      !second.has_alias() || second.expand_opt() != physical::EdgeExpand::EDGE ||
      second.is_optional() || (!second_in && second.direction() != physical::EdgeExpand::OUT) ||
      !is_plain_query_params(first.params()) || !is_plain_query_params(second.params()) ||
      !is_plain_query_params(vertex.params()) ||
      (vertex.has_tag() && vertex.tag().value() != second.alias().value()) ||
      vertex.opt() != (second_in ? physical::GetV::START : physical::GetV::END) ||
      right.plan(2).meta_data_size() != 1 || right.plan(3).meta_data_size() != 1) return no();
  auto first_labels = parse_label_triplets(right.plan(2).meta_data(0));
  auto second_labels = parse_label_triplets(right.plan(3).meta_data(0));
  if (first_labels.empty() || second_labels.empty()) return no();
  std::set<std::tuple<label_t,label_t,label_t>> unique;
  for (const auto& label : second_labels) {
    if (!unique.emplace(label.src_label,label.dst_label,label.edge_label).second) return no();
    const auto tables = parse_tables(vertex.params());
    const auto neighbor = second_in ? label.src_label : label.dst_label;
    if (std::find(tables.begin(),tables.end(),neighbor) == tables.end()) return no();
    for (const auto& a : first_labels)
      if (a.src_label == label.src_label && a.dst_label == label.dst_label &&
          a.edge_label == label.edge_label) return no();
  }
  const auto& count = group.functions(0);
  if (count.aggregate() != physical::GroupBy::AggFunc::COUNT_DISTINCT ||
      count.vars_size() != 1 || !count.vars(0).has_tag() || count.vars(0).has_property() ||
      count.vars(0).tag().id() != second.alias().value() || !count.has_alias()) return no();
  int key = -1, key_out = -1;
  std::set<int> projected{second.alias().value()};
  if (group.mappings_size() == 1) {
    const auto& mapping = group.mappings(0);
    if (!mapping.has_key() || !mapping.key().has_tag() || mapping.key().has_property() || !mapping.has_alias()) return no();
    key = mapping.key().tag().id(); key_out = mapping.alias().value();
    if (!ctx_meta.exist(key) || ctx_meta.get(key).id() != DataTypeId::kInt64) return no();
    projected.insert(key);
  }
  if (!rollup_identities(project, projected)) return no();
  const auto& condition = right.plan(1).opr().select().predicate();
  if (!local_scalar_vertex_filter(condition, anchor)) return no();
  auto predicate = parse_expression(condition, ctx_meta, VarType::kVertex);
  if (!predicate || predicate->type().id() != DataTypeId::kBoolean) return no();
  ContextMeta result;
  for (const auto& meta : final.meta_data()) result.set(meta.alias(),parse_from_ir_data_type(meta.type()));
  if (!result.exist(count.alias().value()) || result.get(count.alias().value()).id() != DataTypeId::kInt64 ||
      (key >= 0 && (!result.exist(key_out) || result.get(key_out).id() != DataTypeId::kInt64 || key_out == count.alias().value()))) return no();
  std::string count_property;
  if (count.has_distinct_count_source()) {
    const auto& source = count.distinct_count_source();
    if (source.has_tag() && source.tag().id() == anchor && source.has_property() &&
        source.property().has_key() && source.property().key().has_name())
      count_property = source.property().key().name();
  }
  VLOG(1) << "Fused optional suffix DISTINCT edge count into OptionalSuffixDistinctCountOpr";
  return std::make_pair(std::make_unique<OptionalSuffixDistinctCountOpr>(
      std::move(first_labels),std::move(second_labels),first_in,second_in,
      anchor,key,key_out,count.alias().value(),std::move(predicate),std::move(count_property)),std::move(result));
}

neug::result<OpBuildResultT> VertexPairRollupOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_VERTEX_PAIR_ROLLUP");
  if ((disabled && std::string_view(disabled) == "1") || op_idx + 5 >= plan.plan_size()) {
    return no();
  }
  const auto& p0 = plan.plan(op_idx).opr().project();
  const auto& g1 = plan.plan(op_idx + 1).opr().group_by();
  const auto& p2 = plan.plan(op_idx + 2).opr().project();
  const auto& p3 = plan.plan(op_idx + 3).opr().project();
  const auto& p4 = plan.plan(op_idx + 4).opr().project();
  const auto& final = plan.plan(op_idx + 5);
  const auto& g5 = final.opr().group_by();
  if (p0.is_append() || p0.mappings_size() != 3 ||
      g1.mappings_size() != 2 || g1.functions_size() != 1 ||
      p3.is_append() || p3.mappings_size() != 4 ||
      g5.mappings_size() != 1 || g5.functions_size() != 3 || final.meta_data_size() != 4) {
    return no();
  }
  const auto& inner = g1.functions(0);
  if (inner.aggregate() != physical::GroupBy::AggFunc::SUM ||
      inner.vars_size() != 1 || !inner.vars(0).has_tag() || inner.vars(0).has_property() ||
      !inner.has_alias()) { return no(); }
  const int first_value = inner.vars(0).tag().id(), first_sum = inner.alias().value();
  std::set<int> key_set;
  for (const auto& key : g1.mappings()) {
    if (!key.has_key() || !key.key().has_tag() || key.key().has_property() ||
        !key.has_alias() || key.key().tag().id() != key.alias().value() ||
        !ctx_meta.exist(key.alias().value()) ||
        ctx_meta.get(key.alias().value()).id() != DataTypeId::kVertex) { return no(); }
    key_set.insert(key.alias().value());
  }
  const auto& out_key = g5.mappings(0);
  if (key_set.size() != 2 || key_set.count(first_value) || key_set.count(first_sum) ||
      !out_key.has_key() || !out_key.key().has_tag() || out_key.key().has_property() ||
      !out_key.has_alias() || !key_set.count(out_key.key().tag().id())) { return no(); }
  const int owner = out_key.key().tag().id();
  int item = -1;
  for (auto key : key_set) { if (key != owner) { item = key; } }
  std::string first_property, second_property;
  std::set<int> identities;
  bool first_found = false;
  for (const auto& mapping : p0.mappings()) {
    int alias = -1;
    if (parse_identity_projection(mapping, alias) && key_set.count(alias)) {
      if (!identities.insert(alias).second) { return no(); }
    } else if (!first_found && mapping.has_alias() && mapping.alias().value() == first_value &&
               edge_sum_zero_case(mapping.expr(), item, first_property)) {
      first_found = true;
    } else { return no(); }
  }
  if (!first_found || identities != key_set) { return no(); }
  auto stage_keys = key_set; stage_keys.insert(first_sum);
  if (!rollup_identities(p2, stage_keys)) { return no(); }
  identities.clear(); int second_value = -1;
  for (const auto& mapping : p3.mappings()) {
    int alias = -1;
    if (parse_identity_projection(mapping, alias) && stage_keys.count(alias)) {
      if (!identities.insert(alias).second) { return no(); }
    } else if (second_value < 0 && mapping.has_alias() &&
               !stage_keys.count(mapping.alias().value()) &&
               edge_sum_zero_case(mapping.expr(), item, second_property)) {
      second_value = mapping.alias().value();
    } else { return no(); }
  }
  if (second_value < 0 || identities != stage_keys) { return no(); }
  stage_keys.insert(second_value);
  if (!rollup_identities(p4, stage_keys)) { return no(); }
  int count_out = -1, first_out = -1, second_out = -1;
  for (const auto& aggregate : g5.functions()) {
    if (aggregate.vars_size() != 1 || !aggregate.vars(0).has_tag() ||
        aggregate.vars(0).has_property() || !aggregate.has_alias()) { return no(); }
    const auto input = aggregate.vars(0).tag().id();
    const auto output = aggregate.alias().value();
    if (aggregate.aggregate() == physical::GroupBy::AggFunc::COUNT && input == item && count_out < 0) {
      count_out = output;
    } else if (aggregate.aggregate() == physical::GroupBy::AggFunc::SUM && input == first_sum && first_out < 0) {
      first_out = output;
    } else if (aggregate.aggregate() == physical::GroupBy::AggFunc::SUM && input == second_value && second_out < 0) {
      second_out = output;
    } else { return no(); }
  }
  const std::set<int> outputs{out_key.alias().value(), count_out, first_out, second_out};
  if (outputs.size() != 4 || outputs.count(-1)) { return no(); }
  // Missing properties evaluate to NULL and are filled with zero. Present
  // properties must be ordinary INT64 columns on every possible item label.
  bool labels_found = false;
  for (const auto& key : g1.mappings()) {
    if (key.key().tag().id() != item) { continue; }
    if (!key.key().has_node_type() || !key.key().node_type().has_graph_type()) { return no(); }
    for (const auto& graph_type : key.key().node_type().graph_type().graph_data_type()) {
      if (!graph_type.has_label()) { return no(); }
      const auto label = graph_type.label().label();
      const auto names = schema.get_vertex_property_names(label);
      const auto types = schema.get_vertex_properties(label);
      for (const auto& name : {first_property, second_property}) {
        if (schema.get_vertex_primary_key_name(label) == name) { return no(); }
        for (size_t i = 0; i < names.size(); ++i) {
          if (names[i] == name && types[i].id() != DataTypeId::kInt64) { return no(); }
        }
      }
      labels_found = true;
    }
  }
  if (!labels_found) { return no(); }
  ContextMeta meta;
  for (const auto& m : final.meta_data()) { meta.set(m.alias(), parse_from_ir_data_type(m.type())); }
  for (auto alias : outputs) {
    if (!meta.exist(alias) || meta.get(alias).id() !=
        (alias == out_key.alias().value() ? DataTypeId::kVertex : DataTypeId::kInt64)) { return no(); }
  }
  VLOG(1) << "Fused pair grouping, property reads and owner rollup into VertexPairRollupOpr";
  return std::make_pair(std::make_unique<VertexPairRollupOpr>(owner, item,
      first_property, second_property, out_key.alias().value(), count_out,
      first_out, second_out), std::move(meta));
}

neug::result<OpBuildResultT> ConditionalNeighborSumAggregateOprBuilder::Build(
    const Schema&, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_CONDITIONAL_NEIGHBOR_SUM_FUSION");
  if (disabled && std::string_view(disabled) == "1") { return no(); }
  if (op_idx + 2 >= plan.plan_size()) { return no(); }
  const auto& edge_plan = plan.plan(op_idx);
  const auto& edge = edge_plan.opr().edge();
  const auto& project_plan = plan.plan(op_idx + 1);
  const auto& project = project_plan.opr().project();
  const auto& group_plan = plan.plan(op_idx + 2);
  const auto& group = group_plan.opr().group_by();
  const bool incoming = edge.direction() == physical::EdgeExpand::IN;
  if (!edge.has_v_tag() || !edge.has_alias() || edge.is_optional() ||
      (!incoming && edge.direction() != physical::EdgeExpand::OUT) ||
      edge.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(edge.params()) || edge_plan.meta_data_size() != 1 ||
      project.is_append() || project.mappings_size() != 1 ||
      project_plan.meta_data_size() != 1 || group.mappings_size() != 0 ||
      group.functions_size() != 1 || group_plan.meta_data_size() != 1) { return no(); }
  const auto input = edge.v_tag().value(), neighbor = edge.alias().value();
  if (!ctx_meta.exist(input) || ctx_meta.get(input).id() != DataTypeId::kVertex ||
      ctx_meta.exist(neighbor)) { return no(); }
  const auto labels = parse_label_triplets(edge_plan.meta_data(0));
  if (labels.empty()) { return no(); }
  const auto& mapping = project.mappings(0);
  const auto& agg = group.functions(0);
  if (!mapping.has_alias() || mapping.expr().operators_size() != 1 ||
      !mapping.expr().operators(0).has_case_() || !agg.has_alias() ||
      agg.aggregate() != physical::GroupBy::AggFunc::SUM ||
      agg.vars_size() != 1 || !agg.vars(0).has_tag() ||
      agg.vars(0).has_property() ||
      agg.vars(0).tag().id() != mapping.alias().value()) { return no(); }
  const auto& c = mapping.expr().operators(0).case_();
  if (c.when_then_expressions_size() != 1) { return no(); }
  const auto& when = c.when_then_expressions(0).when_expression();
  const auto& then = c.when_then_expressions(0).then_result_expression();
  const auto& otherwise = c.else_result_expression();
  auto variable = [](const common::ExprOpr& op) {
    return op.has_var() && op.var().has_tag() && !op.var().has_property();
  };
  if (when.operators_size() != 3 || !variable(when.operators(0)) ||
      !when.operators(1).has_logical() ||
      when.operators(1).logical() != common::Logical::NE ||
      !variable(when.operators(2)) || then.operators_size() != 1 ||
      !variable(then.operators(0)) || otherwise.operators_size() != 1 ||
      !otherwise.operators(0).has_const_() ||
      otherwise.operators(0).const_().item_case() != common::Value::kI64 ||
      otherwise.operators(0).const_().i64() != 0) { return no(); }
  const int left = when.operators(0).var().tag().id();
  const int right = when.operators(2).var().tag().id();
  if ((left == neighbor) == (right == neighbor)) { return no(); }
  const int other = left == neighbor ? right : left;
  const int weight = then.operators(0).var().tag().id();
  if (!ctx_meta.exist(other) || ctx_meta.get(other).id() != DataTypeId::kVertex ||
      !ctx_meta.exist(weight) || ctx_meta.get(weight).id() != DataTypeId::kInt64 ||
      project_plan.meta_data(0).alias() != mapping.alias().value() ||
      parse_from_ir_data_type(project_plan.meta_data(0).type()).id() != DataTypeId::kInt64 ||
      group_plan.meta_data(0).alias() != agg.alias().value() ||
      parse_from_ir_data_type(group_plan.meta_data(0).type()).id() != DataTypeId::kInt64) { return no(); }
  ContextMeta meta;
  meta.set(agg.alias().value(), DataType::INT64);
  VLOG(1) << "Fused mandatory expansion and conditional SUM into ConditionalNeighborSumAggregateOpr";
  return std::make_pair(std::make_unique<ConditionalNeighborSumAggregateOpr>(
      labels, incoming, input, other, weight, agg.alias().value()), std::move(meta));
}

neug::result<OpBuildResultT> FilteredNeighborSumAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_FILTERED_NEIGHBOR_SUM_FUSION");
  if (disabled && std::string_view(disabled) == "1") return no();
  if (op_idx + 3 >= plan.plan_size()) return no();
  const auto& ep = plan.plan(op_idx);
  const auto& edge = ep.opr().edge();
  const auto& predicate = plan.plan(op_idx + 1).opr().select().predicate();
  const auto& pp = plan.plan(op_idx + 2);
  const auto& project = pp.opr().project();
  const auto& gp = plan.plan(op_idx + 3);
  const auto& group = gp.opr().group_by();
  const bool incoming = edge.direction() == physical::EdgeExpand::IN;
  if (!edge.has_v_tag() || !edge.has_alias() || edge.is_optional() ||
      (!incoming && edge.direction() != physical::EdgeExpand::OUT) ||
      edge.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(edge.params()) || ep.meta_data_size() != 1 ||
      project.is_append() || project.mappings_size() != 1 ||
      pp.meta_data_size() != 1 || group.mappings_size() != 0 ||
      group.functions_size() != 1 || gp.meta_data_size() != 1) return no();
  const int input = edge.v_tag().value(), neighbor = edge.alias().value();
  if (!ctx_meta.exist(input) || ctx_meta.get(input).id() != DataTypeId::kVertex ||
      ctx_meta.exist(neighbor)) return no();
  const auto labels = parse_label_triplets(ep.meta_data(0));
  if (labels.empty()) return no();
  auto identity = [](const common::ExprOpr& op) {
    return op.has_var() && op.var().has_tag() && op.var().has_property() &&
           op.var().property().has_id();
  };
  if (predicate.operators_size() != 3 || !identity(predicate.operators(0)) ||
      !predicate.operators(1).has_logical() ||
      predicate.operators(1).logical() != common::Logical::NE ||
      !identity(predicate.operators(2))) return no();
  const int left = predicate.operators(0).var().tag().id();
  const int right = predicate.operators(2).var().tag().id();
  if ((left == neighbor) == (right == neighbor)) return no();
  const int other = left == neighbor ? right : left;
  if (!ctx_meta.exist(other) || ctx_meta.get(other).id() != DataTypeId::kVertex) return no();
  const auto& mapping = project.mappings(0);
  const auto& agg = group.functions(0);
  if (!mapping.has_alias() || !agg.has_alias() ||
      agg.aggregate() != physical::GroupBy::AggFunc::SUM ||
      agg.vars_size() != 1 || !agg.vars(0).has_tag() || agg.vars(0).has_property() ||
      agg.vars(0).tag().id() != mapping.alias().value() ||
      pp.meta_data(0).alias() != mapping.alias().value() ||
      parse_from_ir_data_type(pp.meta_data(0).type()).id() != DataTypeId::kInt64 ||
      gp.meta_data(0).alias() != agg.alias().value() ||
      parse_from_ir_data_type(gp.meta_data(0).type()).id() != DataTypeId::kInt64) return no();
  bool weight_found = false;
  int weight = 0;
  for (const auto& column : ctx_meta.columns()) {
    weight = std::max(weight, column.first + 1);
    std::string property;
    if (column.second.id() == DataTypeId::kEdge &&
        edge_sum_zero_case(mapping.expr(), column.first, property)) weight_found = true;
  }
  if (!weight_found) return no();
  physical::PhysicalPlan weight_plan;
  auto* wp = weight_plan.add_plan();
  *wp = pp;
  wp->mutable_opr()->mutable_project()->set_is_append(true);
  wp->mutable_opr()->mutable_project()->mutable_mappings(0)->mutable_alias()->set_value(weight);
  wp->mutable_meta_data(0)->set_alias(weight);
  auto built = ProjectOprBuilder().Build(schema, ctx_meta, weight_plan, 0);
  if (!built || !built.value().first) return no();
  ContextMeta meta;
  meta.set(agg.alias().value(), DataType::INT64);
  VLOG(1) << "Fused filtered neighbor expansion and edge-weight SUM";
  return std::make_pair(std::make_unique<FilteredNeighborSumAggregateOpr>(
      std::move(built.value().first),
      std::make_unique<ConditionalNeighborSumAggregateOpr>(labels, incoming, input,
          other, weight, agg.alias().value())), std::move(meta));
}

neug::result<OpBuildResultT> FilteredEdgeSumAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no_match = [] { return std::make_pair(nullptr, ContextMeta()); };
  const auto* disabled = std::getenv("NEUG_DISABLE_FILTERED_EDGE_SUM_FUSION");
  if (disabled != nullptr && std::string_view(disabled) == "1") {
    return no_match();
  }
  if (op_idx + 3 >= plan.plan_size()) {
    return no_match();
  }
  const auto& edge_plan = plan.plan(op_idx);
  const auto& edge = edge_plan.opr().edge();
  const auto& vertex = plan.plan(op_idx + 1).opr().vertex();
  const auto& project = plan.plan(op_idx + 2).opr().project();
  const auto& group_plan = plan.plan(op_idx + 3);
  const auto& group = group_plan.opr().group_by();
  const bool incoming = edge.direction() == physical::EdgeExpand::IN;
  if (!edge.has_v_tag() || !edge.has_alias() || edge.is_optional() ||
      (!incoming && edge.direction() != physical::EdgeExpand::OUT) ||
      edge.expand_opt() != physical::EdgeExpand::EDGE ||
      !edge.params().has_predicate() || edge_plan.meta_data_size() != 1 ||
      !vertex.has_alias() ||
      (vertex.has_tag() && vertex.tag().value() != edge.alias().value()) ||
      vertex.opt() != (incoming ? physical::GetV::START : physical::GetV::END) ||
      !is_plain_query_params(vertex.params()) || project.is_append() ||
      project.mappings_size() != 2 || group.mappings_size() != 1 ||
      group.functions_size() != 1 || group_plan.meta_data_size() != 2) {
    return no_match();
  }
  auto edge_params = edge.params();
  edge_params.clear_predicate();
  if (!is_plain_query_params(edge_params) ||
      !ctx_meta.exist(edge.v_tag().value()) ||
      ctx_meta.get(edge.v_tag().value()).id() != DataTypeId::kVertex) {
    return no_match();
  }
  const auto labels = parse_label_triplets(edge_plan.meta_data(0));
  if (labels.size() != 1) {
    return no_match();
  }
  const auto label = labels.front();
  const auto neighbor = incoming ? label.src_label : label.dst_label;
  const auto tables = parse_tables(vertex.params());
  if (tables.size() != 1 || tables.front() != neighbor) {
    return no_match();
  }
  SpecialPredicateConfig config;
  if (!is_special_edge_predicate(schema, labels, edge.params().predicate(),
                                 config) ||
      config.ptype != SPPredicateType::kPropertyGT ||
      config.param_type != DataTypeId::kTimestampMs) {
    return no_match();
  }
  const auto& filter_var = edge.params().predicate().operators(0).var();
  if (filter_var.has_tag() && filter_var.tag().id() != edge.alias().value()) {
    return no_match();
  }
  const auto& key = group.mappings(0);
  const auto& sum = group.functions(0);
  if (!key.has_key() || !key.key().has_tag() || key.key().has_property() ||
      !key.has_alias() || !sum.has_alias() ||
      sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
      sum.vars_size() != 1 || !sum.vars(0).has_tag() ||
      sum.vars(0).has_property() || key.alias().value() == sum.alias().value()) {
    return no_match();
  }
  bool has_key = false, has_value = false;
  std::string property;
  for (const auto& mapping : project.mappings()) {
    int from = -1, to = -1;
    if (mapping.has_alias() &&
        mapping.alias().value() == key.key().tag().id() &&
        parse_variable_projection(mapping, from, to) &&
        from == vertex.alias().value()) {
      has_key = true;
    } else if (mapping.has_alias() &&
               mapping.alias().value() == sum.vars(0).tag().id() &&
               edge_sum_zero_case(mapping.expr(), edge.alias().value(),
                                  property)) {
      has_value = true;
    } else {
      return no_match();
    }
  }
  if (!has_key || !has_value) {
    return no_match();
  }
  const auto& names = schema.get_edge_property_names(
      label.src_label, label.dst_label, label.edge_label);
  const auto types = schema.get_edge_properties(
      label.src_label, label.dst_label, label.edge_label);
  auto find_property = [&](const std::string& name, DataTypeId type) -> int {
    for (size_t i = 0; i < names.size(); ++i) {
      if (names[i] == name && types[i].id() == type) {
        return static_cast<int>(i);
      }
    }
    return -1;
  };
  const auto value_property = find_property(property, DataTypeId::kInt64);
  const auto date_property =
      find_property(config.property_name, DataTypeId::kTimestampMs);
  if (value_property < 0 || date_property < 0) {
    return no_match();
  }
  ContextMeta meta;
  for (const auto& item : group_plan.meta_data()) {
    meta.set(item.alias(), parse_from_ir_data_type(item.type()));
  }
  if (!meta.exist(key.alias().value()) || !meta.exist(sum.alias().value()) ||
      meta.get(key.alias().value()).id() != DataTypeId::kVertex ||
      meta.get(sum.alias().value()).id() != DataTypeId::kInt64) {
    return no_match();
  }
  VLOG(1) << "Fused filtered edge expansion, zero-fill projection and SUM into "
             "FilteredEdgeSumAggregateOpr";
  return std::make_pair(
      std::make_unique<FilteredEdgeSumAggregateOpr>(
          label, incoming, edge.v_tag().value(), key.alias().value(),
          sum.alias().value(), value_property, date_property, std::move(config)),
      std::move(meta));
}

// Each pair row contributes every edge between the two bound vertices, once
// per direction occurrence, mirroring the generic BOTH expand + join plan it
// replaces. Fill values are read straight from the edge table: INT64 fill
// storage has no per-cell null bitmap, so the zero-guarded CASE reads once.
class PairFillSumAggregateOpr : public IOperator {
 public:
  PairFillSumAggregateOpr(LabelTriplet label, int source_tag, int match_tag,
                          int forward_property, int reverse_property,
                          int count_out, int sum_out)
      : label_(label),
        source_tag_(source_tag),
        match_tag_(match_tag),
        forward_property_(forward_property),
        reverse_property_(reverse_property),
        count_out_(count_out),
        sum_out_(sum_out) {}

  std::string get_operator_name() const override {
    return "PairFillSumAggregateOpr";
  }

  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap&,
                             Context&& ctx, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    const auto sources =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(source_tag_));
    const auto matches =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(match_tag_));
    if (!sources || !matches) {
      return Context();
    }
    const auto outgoing = directed_view(graph, label_, false);
    const auto incoming = directed_view(graph, label_, true);
    auto forward = graph.GetEdgeDataAccessor(
        label_.src_label, label_.dst_label, label_.edge_label,
        forward_property_);
    auto reverse = graph.GetEdgeDataAccessor(
        label_.src_label, label_.dst_label, label_.edge_label,
        reverse_property_);
    int64_t count = 0;
    int64_t sum = 0;
    for (size_t row = 0; row < ctx.row_num(); ++row) {
      if ((sources->is_optional() && !sources->has_value(row)) ||
          (matches->is_optional() && !matches->has_value(row))) {
        continue;
      }
      const auto source = sources->get_vertex(row);
      const auto match = matches->get_vertex(row);
      if (source.label_ != label_.src_label ||
          match.label_ != label_.dst_label) {
        continue;
      }
      // Outgoing occurrences start at the source: the reverse fill applies.
      auto edges = outgoing.edges.get_edges(source.vid_);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() != match.vid_) {
          continue;
        }
        sum += reverse.get_typed_data<int64_t>(it);
        ++count;
      }
      // Incoming occurrences start at the neighbor; a self loop coincides
      // with the source and keeps the reverse fill.
      const bool self_loop = source.vid_ == match.vid_;
      edges = incoming.edges.get_edges(source.vid_);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() != match.vid_) {
          continue;
        }
        sum += self_loop ? reverse.get_typed_data<int64_t>(it)
                         : forward.get_typed_data<int64_t>(it);
        ++count;
      }
    }
    ValueColumnBuilder<int64_t> counts, sums;
    counts.push_back_opt(count);
    sums.push_back_opt(sum);
    Context result;
    result.set(count_out_, counts.finish());
    result.set(sum_out_, sums.finish());
    return result;
  }

 private:
  LabelTriplet label_;
  int source_tag_, match_tag_;
  int forward_property_, reverse_property_;
  int count_out_, sum_out_;
};

neug::result<OpBuildResultT> PairFillSumAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  auto no_match = [] { return std::make_pair(nullptr, ContextMeta()); };
  if (const auto* disable = std::getenv("NEUG_DISABLE_PAIR_FILL_SUM");
      disable != nullptr && std::string_view(disable) == "1") {
    return no_match();
  }
  constexpr int kProjectOffset = 1;
  constexpr int kGroupOffset = 2;
  if (op_idx + kGroupOffset >= plan.plan_size()) {
    return no_match();
  }
  const auto& join_op = plan.plan(op_idx);
  if (!join_op.opr().has_join()) {
    return no_match();
  }
  const auto& join = join_op.opr().join();
  const auto& project = plan.plan(op_idx + kProjectOffset).opr().project();
  const auto& last = plan.plan(op_idx + kGroupOffset);
  const auto& group = last.opr().group_by();
  if (join.join_kind() != physical::Join::INNER ||
      join.left_plan().plan_size() != 0 || join.left_keys_size() != 2 ||
      join.right_keys_size() != 2) {
    return no_match();
  }
  const auto& right = join.right_plan();
  if (right.plan_size() != 3 ||
      !right.plan(0).opr().has_dedup() || !right.plan(1).opr().has_edge() ||
      !right.plan(2).opr().has_vertex() ||
      right.plan(1).meta_data_size() != 1) {
    return no_match();
  }
  const auto& edge = right.plan(1).opr().edge();
  const auto& vertex = right.plan(2).opr().vertex();
  if (!edge.has_v_tag() || !edge.has_alias() || edge.is_optional() ||
      edge.direction() != physical::EdgeExpand::BOTH ||
      edge.expand_opt() != physical::EdgeExpand::EDGE ||
      !is_plain_query_params(edge.params()) || !vertex.has_alias() ||
      vertex.opt() != physical::GetV::OTHER ||
      (vertex.has_tag() && vertex.tag().value() != edge.alias().value()) ||
      !is_plain_query_params(vertex.params())) {
    return no_match();
  }
  const auto labels = parse_label_triplets(right.plan(1).meta_data(0));
  if (labels.size() != 1 || labels.front().src_label != labels.front().dst_label) {
    return no_match();
  }
  const auto label = labels.front();
  const auto tables = parse_tables(vertex.params());
  if (tables.size() != 1 || tables[0] != label.dst_label) {
    return no_match();
  }
  const int source_tag = edge.v_tag().value();
  const int match_tag = vertex.alias().value();
  const int edge_alias = edge.alias().value();
  if (source_tag == match_tag || !ctx_meta.exist(source_tag) ||
      !ctx_meta.exist(match_tag) ||
      ctx_meta.get(source_tag).id() != DataTypeId::kVertex ||
      ctx_meta.get(match_tag).id() != DataTypeId::kVertex) {
    return no_match();
  }
  const auto& dedup = right.plan(0).opr().dedup();
  if (dedup.keys_size() != 1 || !dedup.keys(0).has_tag() ||
      dedup.keys(0).has_property() ||
      dedup.keys(0).tag().id() != source_tag) {
    return no_match();
  }
  // The join ties both pair columns; the only nontrivial side is the expanded
  // endpoint, which the fused operator re-checks against the match column.
  std::set<int> key_tags;
  for (int k = 0; k < 2; ++k) {
    const auto& left_key = join.left_keys(k);
    const auto& right_key = join.right_keys(k);
    if (!left_key.has_tag() || !right_key.has_tag() ||
        left_key.has_property() || right_key.has_property() ||
        left_key.tag().id() != right_key.tag().id()) {
      return no_match();
    }
    key_tags.insert(left_key.tag().id());
  }
  if (key_tags != std::set<int>{source_tag, match_tag}) {
    return no_match();
  }
  // PROJECT: CASE WHEN startNode(r)=source THEN <rev guard> ELSE <fwd guard>.
  if (project.is_append() || project.mappings_size() != 1 ||
      !project.mappings(0).has_alias()) {
    return no_match();
  }
  const int projected = project.mappings(0).alias().value();
  const auto& expr = project.mappings(0).expr();
  if (expr.operators_size() != 1 || !expr.operators(0).has_case_()) {
    return no_match();
  }
  const auto& case_expr = expr.operators(0).case_();
  if (case_expr.when_then_expressions_size() != 1) {
    return no_match();
  }
  const auto& when = case_expr.when_then_expressions(0).when_expression();
  auto is_start_node_of_edge = [&](const common::ExprOpr& op) {
    if (!op.has_udf_func() ||
        op.udf_func().name() != "gs.function.startNode" ||
        op.udf_func().parameters_size() != 1 ||
        op.udf_func().parameters(0).operators_size() != 1) {
      return false;
    }
    const auto& arg = op.udf_func().parameters(0).operators(0);
    return arg.has_var() && arg.var().has_tag() && !arg.var().has_property() &&
           arg.var().tag().id() == edge_alias;
  };
  auto is_plain_var_of = [&](const common::ExprOpr& op, int tag) {
    return op.has_var() && op.var().has_tag() && !op.var().has_property() &&
           op.var().tag().id() == tag;
  };
  if (when.operators_size() != 3 || !when.operators(1).has_logical() ||
      when.operators(1).logical() != common::Logical::EQ ||
      !is_start_node_of_edge(when.operators(0)) ||
      !is_plain_var_of(when.operators(2), source_tag)) {
    return no_match();
  }
  std::string reverse_property, forward_property;
  if (!edge_sum_zero_case(
          case_expr.when_then_expressions(0).then_result_expression(),
          edge_alias, reverse_property) ||
      !edge_sum_zero_case(case_expr.else_result_expression(), edge_alias,
                          forward_property) ||
      reverse_property == forward_property) {
    return no_match();
  }
  const auto& names = schema.get_edge_property_names(
      label.src_label, label.dst_label, label.edge_label);
  const auto types = schema.get_edge_properties(
      label.src_label, label.dst_label, label.edge_label);
  auto find_property = [&](const std::string& name) -> int {
    for (size_t i = 0; i < names.size(); ++i) {
      if (names[i] == name) {
        return types[i].id() == DataTypeId::kInt64 ? static_cast<int>(i) : -1;
      }
    }
    return -1;
  };
  const int forward_column = find_property(forward_property);
  const int reverse_column = find_property(reverse_property);
  if (forward_column < 0 || reverse_column < 0) {
    return no_match();
  }
  // GROUP BY: global COUNT(*) plus SUM(projected), no grouping keys.
  if (group.mappings_size() != 0 || group.functions_size() != 2 ||
      last.meta_data_size() != 2) {
    return no_match();
  }
  const auto& count = group.functions(0);
  const auto& sum = group.functions(1);
  if (count.aggregate() != physical::GroupBy::AggFunc::COUNT ||
      !count.has_alias() || count.vars_size() != 0 ||
      sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
      !sum.has_alias() || sum.vars_size() != 1 || !sum.vars(0).has_tag() ||
      sum.vars(0).has_property() || sum.vars(0).tag().id() != projected ||
      count.alias().value() == sum.alias().value()) {
    return no_match();
  }
  ContextMeta meta;
  for (const auto& item : last.meta_data()) {
    meta.set(item.alias(), parse_from_ir_data_type(item.type()));
  }
  if (!meta.exist(count.alias().value()) || !meta.exist(sum.alias().value()) ||
      meta.get(count.alias().value()).id() != DataTypeId::kInt64 ||
      meta.get(sum.alias().value()).id() != DataTypeId::kInt64) {
    return no_match();
  }
  VLOG(1) << "Fused pair edge lookup and fill SUM into PairFillSumAggregateOpr";
  return std::make_pair(
      std::make_unique<PairFillSumAggregateOpr>(
          label, source_tag, match_tag, forward_column, reverse_column,
          count.alias().value(), sum.alias().value()),
      std::move(meta));
}

// Collapses the whole Scan -> Expand(first hop) -> Expand(second hop) ->
// Project(FILL property) -> GroupBy(SUM) shape into one pass over the messages
// reached by the first hop. Every result row pairs one first-hop edge with one
// second-hop edge of the same message, so counting both multiplicities per
// message yields the exact SUM and COUNT(*) without enumerating the scanned
// endpoint, which is typically the larger label.
class TwoHopOccurrenceFillSumOpr : public IOperator {
 public:
  TwoHopOccurrenceFillSumOpr(label_t scan_label,
                             std::vector<LabelTriplet> first_hops,
                             std::vector<LabelTriplet> second_hops,
                             std::string property, bool has_count,
                             int count_out, int sum_out)
      : scan_label_(scan_label),
        first_hops_(std::move(first_hops)),
        second_hops_(std::move(second_hops)),
        property_(std::move(property)),
        has_count_(has_count),
        count_out_(count_out),
        sum_out_(sum_out) {}

  std::string get_operator_name() const override {
    return "TwoHopOccurrenceFillSumOpr";
  }

  neug::result<Context> Eval(IStorageInterface& storage, const ParamsMap&,
                             Context&&, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    using Column = StorageReadInterface::vertex_column_t<int64_t>;
    struct MessageHops {
      std::vector<DirectedView> creators;
      std::vector<DirectedView> tags;
      std::shared_ptr<Column> values;
    };
    phmap::flat_hash_map<label_t, MessageHops> hops;
    for (const auto& label : first_hops_) {
      if (label.dst_label != scan_label_) {
        return Context();
      }
      auto& entry = hops[label.src_label];
      if (!entry.values) {
        entry.values = std::dynamic_pointer_cast<Column>(
            graph.GetVertexPropColumn(label.src_label, property_));
      }
      if (!entry.values) {
        return Context();
      }
      entry.creators.push_back(directed_view(graph, label, false));
    }
    for (const auto& label : second_hops_) {
      const auto it = hops.find(label.src_label);
      if (it == hops.end()) {
        continue;
      }
      it->second.tags.push_back(directed_view(graph, label, false));
    }

    int64_t count = 0;
    int64_t sum = 0;
    for (const auto& item : hops) {
      const label_t message_label = item.first;
      const auto& entry = item.second;
      if (entry.tags.empty()) {
        continue;
      }
      const size_t vnum = graph.GetVertexSet(message_label).size();
      for (size_t vid = 0; vid < vnum; ++vid) {
        // Empty adjacency lists are detected by pointer comparison only, so
        // most padded slots are skipped without any MVCC bitmap probe.
        bool has_tag = false;
        for (const auto& tag : entry.tags) {
          if (!tag.edges.get_edges(vid).empty()) {
            has_tag = true;
            break;
          }
        }
        if (!has_tag) {
          continue;
        }
        int64_t creators = 0;
        for (const auto& creator : entry.creators) {
          const auto edges = creator.edges.get_edges(vid);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            ++creators;
          }
        }
        if (creators == 0) {
          continue;
        }
        int64_t tags = 0;
        for (const auto& tag : entry.tags) {
          const auto edges = tag.edges.get_edges(vid);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            ++tags;
          }
        }
        const int64_t occurrences = creators * tags;
        count += occurrences;
        sum += occurrences * entry.values->get_view(vid);
      }
    }

    ValueColumnBuilder<int64_t> counts, sums;
    if (has_count_) {
      counts.push_back_opt(count);
    }
    if (count == 0) {
      sums.push_back_null();
    } else {
      sums.push_back_opt(sum);
    }
    Context result;
    if (has_count_) {
      result.set(count_out_, counts.finish());
    }
    result.set(sum_out_, sums.finish());
    return result;
  }

 private:
  label_t scan_label_;
  std::vector<LabelTriplet> first_hops_;
  std::vector<LabelTriplet> second_hops_;
  std::string property_;
  bool has_count_;
  int count_out_;
  int sum_out_;
};

neug::result<OpBuildResultT> TwoHopOccurrenceFillSumOprBuilder::Build(
    const Schema& schema, const ContextMeta&,
    const physical::PhysicalPlan& plan, int op_idx) {
  constexpr int kFirstOffset = 1;
  constexpr int kSecondOffset = 2;
  constexpr int kProjectOffset = 3;
  constexpr int kGroupOffset = 4;
  auto no_match = [] { return std::make_pair(nullptr, ContextMeta()); };
  if (plan.plan(op_idx).opr().has_scan() == false) {
    return no_match();
  }
  if (std::getenv("NEUG_DISABLE_TWOHOP_FILL_SUM") != nullptr) {
    return no_match();
  }
  if (op_idx + kGroupOffset >= plan.plan_size()) {
    return no_match();
  }

  const auto& scan = plan.plan(op_idx).opr().scan();
  const auto& first = plan.plan(op_idx + kFirstOffset).opr().edge();
  const auto& second = plan.plan(op_idx + kSecondOffset).opr().edge();
  const auto& project = plan.plan(op_idx + kProjectOffset).opr().project();
  const auto& group = plan.plan(op_idx + kGroupOffset).opr().group_by();
  const auto& last = plan.plan(op_idx + kGroupOffset);
  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.has_idx_predicate() || scan.is_count_only() ||
      !is_plain_query_params(scan.params())) {
    return no_match();
  }
  const auto creator_labels = parse_tables(scan.params());
  if (creator_labels.size() != 1) {
    return no_match();
  }
  const label_t creator_label = creator_labels.front();

  if (!first.has_v_tag() || first.v_tag().value() != scan.alias().value() ||
      first.is_optional() || first.direction() != physical::EdgeExpand::IN ||
      first.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(first.params()) ||
      plan.plan(op_idx + kFirstOffset).meta_data_size() < 1) {
    return no_match();
  }
  if (!second.has_v_tag() || !first.has_alias() ||
      second.v_tag().value() != first.alias().value() ||
      second.is_optional() || second.direction() != physical::EdgeExpand::OUT ||
      second.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(second.params()) ||
      plan.plan(op_idx + kSecondOffset).meta_data_size() < 1) {
    return no_match();
  }

  const auto message_labels =
      parse_label_triplets(plan.plan(op_idx + kFirstOffset).meta_data(0));
  if (message_labels.empty()) {
    return no_match();
  }
  for (const auto& label : message_labels) {
    if (label.dst_label != creator_label) {
      return no_match();
    }
  }
  const auto tag_labels =
      parse_label_triplets(plan.plan(op_idx + kSecondOffset).meta_data(0));
  if (tag_labels.empty()) {
    return no_match();
  }
  std::unordered_set<label_t> messages(message_labels.size());
  for (const auto& label : message_labels) {
    messages.insert(label.src_label);
  }
  for (const auto& label : tag_labels) {
    if (!messages.contains(label.src_label)) {
      return no_match();
    }
  }

  int property_input = -1;
  int property_alias = -1;
  std::string property_name;
  if (project.mappings_size() != 1 ||
      !parse_property_projection(project.mappings(0), property_input,
                                 property_alias, property_name) ||
      property_input != first.alias().value()) {
    return no_match();
  }
  for (const auto& label : messages) {
    const auto names = schema.get_vertex_property_names(label);
    const auto types = schema.get_vertex_properties_id(label);
    const auto it = std::find(names.begin(), names.end(), property_name);
    if (it == names.end() ||
        types[static_cast<size_t>(it - names.begin())] !=
            DataTypeId::kInt64) {
      return no_match();
    }
  }

  if (group.mappings_size() != 0 ||
      (group.functions_size() != 1 && group.functions_size() != 2) ||
      last.meta_data_size() != static_cast<int>(group.functions_size())) {
    return no_match();
  }
  bool has_count = false;
  size_t sum_offset = 0;
  if (group.functions_size() == 2) {
    const auto& count = group.functions(0);
    const auto& sum = group.functions(1);
    if (count.aggregate() != physical::GroupBy::AggFunc::COUNT ||
        count.vars_size() != 0 || !count.has_alias() ||
        sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
        sum.vars_size() != 1 ||
        sum.vars(0).has_property() || !sum.vars(0).has_tag() ||
        sum.vars(0).tag().id() != property_alias ||
        !sum.has_alias()) {
      return no_match();
    }
    has_count = true;
    sum_offset = 1;
  } else {
    const auto& sum = group.functions(0);
    if (sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
        sum.vars_size() != 1 ||
        sum.vars(0).has_property() || !sum.vars(0).has_tag() ||
        sum.vars(0).tag().id() != property_alias ||
        !sum.has_alias()) {
      return no_match();
    }
  }
  const auto& sum = group.functions(sum_offset);

  ContextMeta meta;
  for (const auto& item : last.meta_data()) {
    meta.set(item.alias(), parse_from_ir_data_type(item.type()));
  }
  if (!meta.exist(sum.alias().value()) ||
      meta.get(sum.alias().value()).id() != DataTypeId::kInt64) {
    return no_match();
  }
  if (has_count &&
      (!meta.exist(group.functions(0).alias().value()) ||
       meta.get(group.functions(0).alias().value()).id() !=
           DataTypeId::kInt64)) {
    return no_match();
  }
  VLOG(1) << "Fused two-hop occurrence counting and fill SUM into "
             "TwoHopOccurrenceFillSumOpr";
  return std::make_pair(
      std::make_unique<TwoHopOccurrenceFillSumOpr>(
          creator_label, message_labels, tag_labels, property_name, has_count,
          has_count ? group.functions(0).alias().value() : -1,
          sum.alias().value()),
      std::move(meta));
}

neug::result<OpBuildResultT> OptionalNeighborSumAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  constexpr int kProjectOffset = 1;
  constexpr int kGroupOffset = 2;
  if (op_idx + kGroupOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& edge = plan.plan(op_idx).opr().edge();
  const auto& project = plan.plan(op_idx + kProjectOffset).opr().project();
  const auto& group = plan.plan(op_idx + kGroupOffset).opr().group_by();
  if (!edge.has_v_tag() || !edge.has_alias() || !edge.is_optional() ||
      edge.direction() != physical::EdgeExpand::IN ||
      edge.expand_opt() != physical::EdgeExpand::VERTEX ||
      !is_plain_query_params(edge.params()) || project.is_append() ||
      project.mappings_size() != 4 || group.mappings_size() != 3 ||
      group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const int input_alias = edge.v_tag().value();
  const int neighbor_alias = edge.alias().value();
  if (!ctx_meta.exist(input_alias) ||
      ctx_meta.get(input_alias).id() != DataTypeId::kVertex) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto edge_labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
  if (edge_labels.size() != 2) {
    return std::make_pair(nullptr, ContextMeta());
  }
  std::set<std::string> neighbor_names;
  std::optional<label_t> target_label;
  for (const auto& label : edge_labels) {
    if (schema.get_edge_label_name(label.edge_label) != "HASCREATOR" ||
        schema.get_vertex_label_name(label.dst_label) != "PERSON") {
      return std::make_pair(nullptr, ContextMeta());
    }
    if (target_label.has_value() && *target_label != label.dst_label) {
      return std::make_pair(nullptr, ContextMeta());
    }
    target_label = label.dst_label;
    neighbor_names.insert(schema.get_vertex_label_name(label.src_label));
  }
  if (neighbor_names != std::set<std::string>{"COMMENT", "POST"}) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& aggregate = group.functions(0);
  if (aggregate.aggregate() != physical::GroupBy::AggFunc::SUM ||
      aggregate.vars_size() != 1 || !aggregate.vars(0).has_tag() ||
      !aggregate.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int summand_alias = aggregate.vars(0).tag().id();
  const int sum_alias = aggregate.alias().value();

  const physical::Project_ExprAlias* summand_mapping = nullptr;
  const physical::Project_ExprAlias* person_mapping = nullptr;
  const physical::Project_ExprAlias* date_mapping = nullptr;
  const physical::Project_ExprAlias* creation_date_mapping = nullptr;
  for (const auto& mapping : project.mappings()) {
    if (!mapping.has_alias() || !mapping.has_expr()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    const int output_alias = mapping.alias().value();
    int mapping_input = -1;
    int ignored_output = -1;
    std::string property_name;
    if (output_alias == summand_alias) {
      summand_mapping = &mapping;
    } else if (parse_variable_projection(mapping, mapping_input,
                                         ignored_output) &&
               mapping_input == input_alias) {
      person_mapping = &mapping;
    } else if (parse_property_projection(mapping, mapping_input,
                                         ignored_output, property_name) &&
               mapping_input == input_alias &&
               property_name == "creationDate") {
      creation_date_mapping = &mapping;
    } else if (mapping.expr().operators_size() == 1 &&
               mapping.expr().operators(0).has_to_datetime()) {
      date_mapping = &mapping;
    }
  }
  if (summand_mapping == nullptr || person_mapping == nullptr ||
      date_mapping == nullptr || creation_date_mapping == nullptr ||
      summand_mapping->expr().operators_size() != 1 ||
      !summand_mapping->expr().operators(0).has_case_()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& case_expr = summand_mapping->expr().operators(0).case_();
  if (case_expr.when_then_expressions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& then_expr =
      case_expr.when_then_expressions(0).then_result_expression();
  const auto& else_expr = case_expr.else_result_expression();
  if (then_expr.operators_size() != 1 ||
      !then_expr.operators(0).has_const_() ||
      then_expr.operators(0).const_().item_case() != common::Value::kI64 ||
      then_expr.operators(0).const_().i64() != 1 ||
      else_expr.operators_size() != 1 ||
      !else_expr.operators(0).has_const_() ||
      else_expr.operators(0).const_().item_case() != common::Value::kI64 ||
      else_expr.operators(0).const_().i64() != 0) {
    return std::make_pair(nullptr, ContextMeta());
  }

  common::Expression neighbor_predicate;
  const auto& when_expr =
      case_expr.when_then_expressions(0).when_expression();
  if (!exact_date_condition(when_expr, neighbor_alias, neighbor_predicate)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const std::set<int> expected_group_keys{
      person_mapping->alias().value(), date_mapping->alias().value(),
      creation_date_mapping->alias().value()};
  std::set<int> actual_group_keys;
  for (const auto& mapping : group.mappings()) {
    if (!mapping.has_key() || !mapping.key().has_tag() ||
        mapping.key().has_property() || !mapping.has_alias() ||
        mapping.key().tag().id() != mapping.alias().value()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    actual_group_keys.insert(mapping.key().tag().id());
  }
  if (actual_group_keys != expected_group_keys) {
    return std::make_pair(nullptr, ContextMeta());
  }

  ContextMeta neighbor_meta = ctx_meta;
  neighbor_meta.set(neighbor_alias, DataType::VERTEX);
  auto predicate =
      parse_expression(neighbor_predicate, neighbor_meta, VarType::kVertex);
  if (predicate == nullptr ||
      predicate->type().id() != DataTypeId::kBoolean) {
    return std::make_pair(nullptr, ContextMeta());
  }

  std::vector<std::tuple<common::Expression, int, std::unique_ptr<ExprBase>>>
      key_expr_infos;
  key_expr_infos.reserve(3);
  for (const auto* mapping :
       {person_mapping, date_mapping, creation_date_mapping}) {
    key_expr_infos.emplace_back(
        mapping->expr(), mapping->alias().value(),
        parse_expression(mapping->expr(), ctx_meta, VarType::kRecord));
  }
  std::vector<std::unique_ptr<ProjectExprBuilderBase>> key_builders;
  std::vector<std::unique_ptr<ProjectExprBuilderBase>>
      fallback_key_builders;
  create_project_expr_builders(std::move(key_expr_infos), key_builders,
                               fallback_key_builders);

  ContextMeta result_meta;
  const auto& group_plan = plan.plan(op_idx + kGroupOffset);
  if (group_plan.meta_data_size() != group.mappings_size() + 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  for (int i = 0; i < group.mappings_size(); ++i) {
    result_meta.set(group.mappings(i).alias().value(),
                    parse_from_ir_data_type(group_plan.meta_data(i).type()));
  }
  result_meta.set(
      sum_alias,
      parse_from_ir_data_type(
          group_plan.meta_data(group.mappings_size()).type()));

  VLOG(1) << "Fused optional HASCREATOR expansion, CASE projection, and SUM "
             "aggregation into OptionalNeighborSumAggregateOpr";
  return std::make_pair(
      std::make_unique<OptionalNeighborSumAggregateOpr>(
          input_alias, sum_alias, edge_labels, std::move(predicate),
          std::move(key_builders), std::move(fallback_key_builders)),
      std::move(result_meta));
}

neug::result<OpBuildResultT>
OptionalCreatorLikesAggregateOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  if (const auto* disable =
          std::getenv("NEUG_DISABLE_BI13_LIKES_FUSION");
      disable != nullptr && std::string_view(disable) == "1") {
    return std::make_pair(nullptr, ContextMeta());
  }
  constexpr int kFirstProjectOffset = 1;
  constexpr int kFirstGroupOffset = 2;
  constexpr int kMiddleProjectOffset = 3;
  constexpr int kSecondJoinOffset = 4;
  constexpr int kSecondProjectOffset = 5;
  constexpr int kSecondGroupOffset = 6;
  if (op_idx + kSecondGroupOffset >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  CreatorLikesJoinShape first_join;
  CreatorLikesJoinShape second_join;
  if (!parse_creator_likes_join(schema, plan.plan(op_idx), first_join) ||
      !parse_creator_likes_join(
          schema, plan.plan(op_idx + kSecondJoinOffset), second_join) ||
      first_join.person_alias != second_join.person_alias ||
      first_join.person_label != second_join.person_label ||
      first_join.creator_labels != second_join.creator_labels ||
      first_join.like_labels != second_join.like_labels ||
      !ctx_meta.exist(first_join.person_alias) ||
      ctx_meta.get(first_join.person_alias).id() != DataTypeId::kVertex) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& first_project =
      plan.plan(op_idx + kFirstProjectOffset).opr().project();
  if (first_project.is_append() || first_project.mappings_size() != 3) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const common::Case* membership_case = nullptr;
  int membership_summand_alias = -1;
  int list_alias = -1;
  bool has_person_mapping = false;
  for (const auto& mapping : first_project.mappings()) {
    const common::Case* case_expr = nullptr;
    if (parse_zero_one_case(mapping, case_expr)) {
      if (membership_case != nullptr) {
        return std::make_pair(nullptr, ContextMeta());
      }
      membership_case = case_expr;
      membership_summand_alias = mapping.alias().value();
      continue;
    }
    int input_alias = -1;
    int output_alias = -1;
    if (!parse_variable_projection(mapping, input_alias, output_alias) ||
        input_alias != output_alias) {
      return std::make_pair(nullptr, ContextMeta());
    }
    if (output_alias == first_join.person_alias) {
      has_person_mapping = true;
    } else if (list_alias < 0) {
      list_alias = output_alias;
    } else {
      return std::make_pair(nullptr, ContextMeta());
    }
  }
  if (membership_case == nullptr || !has_person_mapping || list_alias < 0 ||
      !ctx_meta.exist(list_alias)) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& membership_when =
      membership_case->when_then_expressions(0).when_expression();
  std::vector<int> membership_vars;
  bool has_within = false;
  for (const auto& op : membership_when.operators()) {
    if (op.has_logical() && op.logical() == common::Logical::WITHIN) {
      has_within = true;
    }
    if (op.has_var() && op.var().has_tag() && !op.var().has_property()) {
      membership_vars.push_back(op.var().tag().id());
    }
  }
  int member_position = 0;
  auto operand = [&](int alias) {
    const auto size = membership_when.operators_size();
    bool parenthesized =
        member_position < size &&
        membership_when.operators(member_position).has_brace() &&
        membership_when.operators(member_position).brace() ==
            common::ExprOpr::LEFT_BRACE;
    if (parenthesized)
      ++member_position;
    if (member_position >= size)
      return false;
    const auto& op = membership_when.operators(member_position++);
    if (!op.has_var() || !op.var().has_tag() || op.var().has_property() ||
        op.var().tag().id() != alias)
      return false;
    if (parenthesized) {
      if (member_position >= size ||
          !membership_when.operators(member_position).has_brace() ||
          membership_when.operators(member_position).brace() !=
              common::ExprOpr::RIGHT_BRACE)
        return false;
      ++member_position;
    }
    return true;
  };
  bool membership_shape = operand(first_join.liker_alias);
  if (membership_shape) {
    membership_shape =
        member_position < membership_when.operators_size() &&
        membership_when.operators(member_position).has_logical() &&
        membership_when.operators(member_position).logical() ==
            common::Logical::WITHIN;
    ++member_position;
  }
  membership_shape = membership_shape && operand(list_alias) &&
                     member_position == membership_when.operators_size();
  if (!membership_shape ||
      !collect_unwind_membership(plan, op_idx, list_alias,
                                 first_join.person_alias) ||
      !has_within || membership_vars.size() != 2 ||
      membership_vars[0] != first_join.liker_alias ||
      membership_vars[1] != list_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& first_group =
      plan.plan(op_idx + kFirstGroupOffset).opr().group_by();
  if (first_group.mappings_size() != 2 ||
      first_group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  std::set<int> first_group_keys;
  for (const auto& mapping : first_group.mappings()) {
    if (!mapping.has_key() || !mapping.key().has_tag() ||
        mapping.key().has_property() || !mapping.has_alias() ||
        mapping.key().tag().id() != mapping.alias().value()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    first_group_keys.insert(mapping.alias().value());
  }
  const auto& zombie_sum = first_group.functions(0);
  if (first_group_keys !=
          std::set<int>{first_join.person_alias, list_alias} ||
      zombie_sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
      zombie_sum.vars_size() != 1 || !zombie_sum.vars(0).has_tag() ||
      zombie_sum.vars(0).has_property() ||
      zombie_sum.vars(0).tag().id() != membership_summand_alias ||
      !zombie_sum.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int zombie_like_count_alias = zombie_sum.alias().value();

  const auto& middle_project =
      plan.plan(op_idx + kMiddleProjectOffset).opr().project();
  if (!parse_identity_project(
          middle_project,
          {first_join.person_alias, list_alias, zombie_like_count_alias})) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& second_project =
      plan.plan(op_idx + kSecondProjectOffset).opr().project();
  if (second_project.is_append() || second_project.mappings_size() != 3) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const common::Case* eligible_case = nullptr;
  int eligible_summand_alias = -1;
  std::set<int> second_identity_aliases;
  for (const auto& mapping : second_project.mappings()) {
    const common::Case* case_expr = nullptr;
    if (parse_zero_one_case(mapping, case_expr)) {
      if (eligible_case != nullptr) {
        return std::make_pair(nullptr, ContextMeta());
      }
      eligible_case = case_expr;
      eligible_summand_alias = mapping.alias().value();
      continue;
    }
    int input_alias = -1;
    int output_alias = -1;
    if (!parse_variable_projection(mapping, input_alias, output_alias) ||
        input_alias != output_alias) {
      return std::make_pair(nullptr, ContextMeta());
    }
    second_identity_aliases.insert(output_alias);
  }
  if (eligible_case == nullptr ||
      second_identity_aliases !=
          std::set<int>{first_join.person_alias,
                        zombie_like_count_alias}) {
    return std::make_pair(nullptr, ContextMeta());
  }

  common::Expression eligible_liker_predicate;
  const auto& eligible_when =
      eligible_case->when_then_expressions(0).when_expression();
  if (!exact_date_condition(eligible_when, second_join.liker_alias,
                            eligible_liker_predicate)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& second_group =
      plan.plan(op_idx + kSecondGroupOffset).opr().group_by();
  if (second_group.mappings_size() != 2 ||
      second_group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  std::set<int> second_group_keys;
  for (const auto& mapping : second_group.mappings()) {
    if (!mapping.has_key() || !mapping.key().has_tag() ||
        mapping.key().has_property() || !mapping.has_alias() ||
        mapping.key().tag().id() != mapping.alias().value()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    second_group_keys.insert(mapping.alias().value());
  }
  const auto& total_sum = second_group.functions(0);
  if (second_group_keys !=
          std::set<int>{first_join.person_alias,
                        zombie_like_count_alias} ||
      total_sum.aggregate() != physical::GroupBy::AggFunc::SUM ||
      total_sum.vars_size() != 1 || !total_sum.vars(0).has_tag() ||
      total_sum.vars(0).has_property() ||
      total_sum.vars(0).tag().id() != eligible_summand_alias ||
      !total_sum.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const int total_like_count_alias = total_sum.alias().value();

  ContextMeta predicate_meta = ctx_meta;
  predicate_meta.set(second_join.liker_alias, DataType::VERTEX);
  auto predicate = parse_expression(eligible_liker_predicate, predicate_meta,
                                    VarType::kVertex);
  if (predicate == nullptr ||
      predicate->type().id() != DataTypeId::kBoolean) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& group_plan = plan.plan(op_idx + kSecondGroupOffset);
  if (group_plan.meta_data_size() != 3) {
    return std::make_pair(nullptr, ContextMeta());
  }
  ContextMeta result_meta;
  for (const auto& metadata : group_plan.meta_data()) {
    result_meta.set(metadata.alias(),
                    parse_from_ir_data_type(metadata.type()));
  }

  VLOG(1) << "Fused BI13's two optional HASCREATOR/LIKES aggregates into "
             "OptionalCreatorLikesAggregateOpr";
  return std::make_pair(
      std::make_unique<OptionalCreatorLikesAggregateOpr>(
          first_join.person_alias, zombie_like_count_alias,
          total_like_count_alias, first_join.person_label,
          first_join.creator_labels, first_join.like_labels,
          std::move(predicate)),
      std::move(result_meta));
}

}  // namespace neug::execution::ops
