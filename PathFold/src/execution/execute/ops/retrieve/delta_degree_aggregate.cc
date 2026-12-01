#include "neug/storages/csr/generic_view_utils.h"
/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include "neug/execution/execute/ops/retrieve/delta_degree_aggregate.h"
#include "neug/execution/expression/expr.h"

#include <algorithm>
#include <array>
#include <cstdlib>
#include <cstdint>
#include <limits>
#include <memory>
#include <optional>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include <glog/logging.h>

#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/storages/graph/schema.h"

namespace neug::execution::ops {
namespace {

int alias_value(const google::protobuf::Int32Value& alias) {
  return alias.value();
}

bool is_const_one_projection(const physical::Project_ExprAlias& mapping,
                             int32_t& output_alias) {
  if (!mapping.has_alias() || !mapping.has_expr() ||
      mapping.expr().operators_size() != 1) {
    return false;
  }
  const auto& op = mapping.expr().operators(0);
  if (!op.has_const_()) {
    return false;
  }
  const auto& value = op.const_();
  bool is_one = false;
  if (value.item_case() == common::Value::kI32) {
    is_one = value.i32() == 1;
  } else if (value.item_case() == common::Value::kI64) {
    is_one = value.i64() == 1;
  }
  if (!is_one) {
    return false;
  }
  output_alias = alias_value(mapping.alias());
  return true;
}

bool is_plain_params(const algebra::QueryParams& params) {
  return !params.has_predicate() && !params.has_limit() &&
         params.columns_size() == 0 && !params.is_all_columns() &&
         params.extra().empty() &&
         (params.sample_ratio() == 0.0 || params.sample_ratio() == 1.0);
}

bool edge_name_is(const Schema& schema, label_t edge_label,
                  const std::string& expected) {
  try {
    return schema.get_edge_label_name(edge_label) == expected;
  } catch (const std::exception&) {
    return false;
  }
}

bool parse_sum_of_const_one_tail(const physical::Project& project,
                                 const physical::GroupBy& group,
                                 int32_t& group_input_alias,
                                 int32_t& key_output_alias,
                                 int32_t& count_output_alias) {
  if (!project.is_append() || project.mappings_size() != 1 ||
      group.mappings_size() != 1 || group.functions_size() != 1) {
    return false;
  }
  int32_t contribution_alias = -1;
  if (!is_const_one_projection(project.mappings(0), contribution_alias)) {
    return false;
  }
  const auto& group_key = group.mappings(0);
  const auto& sum = group.functions(0);
  if (!group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      sum.aggregate() != physical::GroupBy_AggFunc_Aggregate_SUM ||
      sum.vars_size() != 1 || !sum.vars(0).has_tag() ||
      sum.vars(0).has_property() ||
      sum.vars(0).tag().id() != contribution_alias || !sum.has_alias()) {
    return false;
  }
  group_input_alias = group_key.key().tag().id();
  key_output_alias = group_key.alias().value();
  count_output_alias = sum.alias().value();
  return true;
}

bool expression_has_double_const(const common::Expression& expr,
                                 double expected) {
  for (const auto& op : expr.operators()) {
    if (op.has_const_() && op.const_().item_case() == common::Value::kF64 &&
        op.const_().f64() == expected) {
      return true;
    }
    if (op.has_case_()) {
      const auto& case_op = op.case_();
      for (const auto& when_then : case_op.when_then_expressions()) {
        if (expression_has_double_const(when_then.when_expression(),
                                        expected) ||
            expression_has_double_const(when_then.then_result_expression(),
                                        expected)) {
          return true;
        }
      }
      if (expression_has_double_const(case_op.else_result_expression(),
                                      expected)) {
        return true;
      }
    }
    if (op.has_scalar_func()) {
      for (const auto& param : op.scalar_func().parameters()) {
        if (expression_has_double_const(param, expected)) {
          return true;
        }
      }
    }
  }
  return false;
}

void add_delta(std::unordered_map<vid_t, int64_t>& deltas, vid_t vid,
               int64_t delta) {
  if (delta == 0) {
    return;
  }
  deltas[vid] += delta;
}

int64_t visible_degree(const NbrList& edges) {
  return count_visible_neighbors(edges);
}

Context finish_vertex_deltas(label_t label, int32_t key_alias,
                             int32_t count_alias,
                             std::unordered_map<vid_t, int64_t>&& deltas) {
  std::vector<std::pair<vid_t, int64_t>> rows;
  rows.reserve(deltas.size());
  for (const auto& [vid, delta] : deltas) {
    if (delta != 0) {
      rows.emplace_back(vid, delta);
    }
  }
  std::sort(rows.begin(), rows.end(),
            [](const auto& lhs, const auto& rhs) {
              return lhs.first < rhs.first;
            });

  MSVertexColumnBuilder key_builder(label);
  ValueColumnBuilder<int64_t> count_builder;
  key_builder.reserve(rows.size());
  count_builder.reserve(rows.size());
  for (const auto& [vid, delta] : rows) {
    key_builder.push_back_vertex({label, vid});
    count_builder.push_back_opt(delta);
  }

  Context result;
  result.set(key_alias, key_builder.finish());
  result.set(count_alias, count_builder.finish());
  return result;
}

// Small VID domains (for example authors) fit in cache. Avoid one hash-node
// allocation per key and the subsequent sort, retaining sparse accumulation
// when the domain is large relative to the event batch.
class VertexCountDeltas {
 public:
  VertexCountDeltas(size_t vertices, size_t events) {
    if (vertices && vertices <= (1u << 20) &&
        vertices <= std::max<size_t>(events * 8, 1u << 16)) {
      dense_.resize(vertices, 0);
    } else {
      sparse_.reserve(std::min(vertices, events));
    }
  }

  void add(vid_t vertex, int64_t count) {
    if (count == 0)
      return;
    if (!dense_.empty())
      dense_.at(vertex) += count;
    else
      add_delta(sparse_, vertex, count);
  }

  Context finish(label_t label, int32_t key_alias, int32_t count_alias) {
    if (dense_.empty())
      return finish_vertex_deltas(label, key_alias, count_alias,
                                  std::move(sparse_));
    MSVertexColumnBuilder keys(label);
    ValueColumnBuilder<int64_t> counts;
    keys.reserve(dense_.size());
    counts.reserve(dense_.size());
    for (size_t vertex = 0; vertex < dense_.size(); ++vertex) {
      if (dense_[vertex] == 0)
        continue;
      keys.push_back_vertex({label, static_cast<vid_t>(vertex)});
      counts.push_back_opt(dense_[vertex]);
    }
    Context result;
    result.set(key_alias, keys.finish());
    result.set(count_alias, counts.finish());
    return result;
  }

 private:
  std::vector<int64_t> dense_;
  std::unordered_map<vid_t, int64_t> sparse_;
};

class MaintenanceEventInputOpr : public IOperator {
 public:
  explicit MaintenanceEventInputOpr(MaintenanceInputContract contract)
      : contract_(contract) {}

  std::string get_operator_name() const override {
    return "MaintenanceEventInputOpr";
  }

  std::optional<MaintenanceInputContract> get_maintenance_input_contract()
      const override {
    return contract_;
  }

  neug::result<Context> Eval(IStorageInterface&, const ParamsMap&,
                             Context&& ctx, OprTimer*) override {
    return std::move(ctx);
  }

 private:
  MaintenanceInputContract contract_;
};

class DeltaCreatorLikesByLikesOpr : public IOperator {
 public:
  DeltaCreatorLikesByLikesOpr(int32_t message_alias,
                              label_t creator_label,
                              std::vector<LabelTriplet> creator_edges,
                              int32_t key_alias,
                              int32_t count_alias,
                              MaintenanceInputContract contract)
      : message_alias_(message_alias),
        creator_label_(creator_label),
        creator_edges_(std::move(creator_edges)),
        key_alias_(key_alias),
        count_alias_(count_alias),
        contract_(contract) {}

  std::string get_operator_name() const override {
    return "DeltaCreatorLikesByLikesOpr";
  }

  std::optional<MaintenanceInputContract> get_maintenance_input_contract()
      const override {
    return contract_;
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap&, Context&& ctx,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto messages =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(message_alias_));
    if (messages == nullptr) {
      RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                          "DeltaCreatorLikesByLikesOpr requires message "
                          "vertex input"));
    }
    std::unordered_map<label_t, GenericView> creator_views;
    creator_views.reserve(creator_edges_.size());
    for (const auto& edge : creator_edges_) {
      creator_views.emplace(
          edge.src_label,
          graph.GetGenericOutgoingGraphView(edge.src_label, edge.dst_label,
                                            edge.edge_label));
    }
    VertexCountDeltas deltas(graph.GetVertexSet(creator_label_).size(),
                             messages->size());
    if (auto single = std::dynamic_pointer_cast<SLVertexColumn>(messages);
        single && !single->is_optional()) {
      const auto view = creator_views.find(single->label());
      if (view != creator_views.end()) {
        const auto& messages = single->vertices();
        // Randomly sampled messages cause dependent pointer loads into
        // their adjacency lists. Fetch later lists while counting this one.
        for (size_t i = 0; i < messages.size(); ++i) {
          if (i + 16 < messages.size())
            __builtin_prefetch(
                view->second.get_edges(messages[i + 16]).start_ptr, 0, 1);
          for (auto creator : view->second.get_edges(messages[i]))
            deltas.add(creator, 1);
        }
        return deltas.finish(creator_label_, key_alias_, count_alias_);
      }
    }
    for (size_t i = 0; i < messages->size(); ++i) {
      const auto message = messages->get_vertex(i);
      const auto view_it = creator_views.find(message.label());
      if (view_it == creator_views.end()) {
        RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                            "DeltaCreatorLikesByLikesOpr message label "
                            "mismatch"));
      }
      const auto creators = view_it->second.get_edges(message.vid());
      for (auto it = creators.begin(); it != creators.end(); ++it) {
        deltas.add(it.get_vertex(), 1);
      }
    }
    return deltas.finish(creator_label_, key_alias_, count_alias_);
  }

 private:
  int32_t message_alias_;
  label_t creator_label_;
  std::vector<LabelTriplet> creator_edges_;
  int32_t key_alias_;
  int32_t count_alias_;
  MaintenanceInputContract contract_;
};

class DeltaCreatorLikesByCreatorOpr : public IOperator {
 public:
  DeltaCreatorLikesByCreatorOpr(int32_t creator_alias, int32_t message_alias,
                                label_t creator_label,
                                std::vector<LabelTriplet> likes_edges,
                                int32_t key_alias,
                                int32_t count_alias,
                                MaintenanceInputContract contract)
      : creator_alias_(creator_alias),
        message_alias_(message_alias),
        creator_label_(creator_label),
        likes_edges_(std::move(likes_edges)),
        key_alias_(key_alias),
        count_alias_(count_alias),
        contract_(contract) {}

  std::string get_operator_name() const override {
    return "DeltaCreatorLikesByCreatorOpr";
  }

  std::optional<MaintenanceInputContract> get_maintenance_input_contract()
      const override {
    return contract_;
  }

  neug::result<Context> Eval(IStorageInterface& graph_interface,
                             const ParamsMap&, Context&& ctx,
                             OprTimer*) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto creators =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(creator_alias_));
    auto messages =
        std::dynamic_pointer_cast<IVertexColumn>(ctx.get(message_alias_));
    if (creators == nullptr || messages == nullptr ||
        creators->size() != messages->size()) {
      RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                          "DeltaCreatorLikesByCreatorOpr requires aligned "
                          "creator/message vertex inputs"));
    }
    std::unordered_map<label_t, GenericView> likes_views;
    likes_views.reserve(likes_edges_.size());
    for (const auto& edge : likes_edges_) {
      likes_views.emplace(
          edge.dst_label,
          graph.GetGenericIncomingGraphView(edge.dst_label, edge.src_label,
                                            edge.edge_label));
    }
    VertexCountDeltas deltas(graph.GetVertexSet(creator_label_).size(),
                             creators->size());
    auto single_messages = std::dynamic_pointer_cast<SLVertexColumn>(messages);
    auto single_creators = std::dynamic_pointer_cast<SLVertexColumn>(creators);
    if (single_messages && single_creators && !single_messages->is_optional() &&
        !single_creators->is_optional() &&
        single_creators->label() == creator_label_) {
      const auto view = likes_views.find(single_messages->label());
      if (view != likes_views.end()) {
        const auto& message_ids = single_messages->vertices();
        const auto& creator_ids = single_creators->vertices();
        for (size_t i = 0; i < message_ids.size(); ++i) {
          deltas.add(creator_ids[i],
                     visible_degree(view->second.get_edges(message_ids[i])));
        }
        return deltas.finish(creator_label_, key_alias_, count_alias_);
      }
    }
    for (size_t i = 0; i < creators->size(); ++i) {
      const auto creator = creators->get_vertex(i);
      const auto message = messages->get_vertex(i);
      const auto view_it = likes_views.find(message.label());
      if (creator.label() != creator_label_ || view_it == likes_views.end()) {
        RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                            "DeltaCreatorLikesByCreatorOpr input label "
                            "mismatch"));
      }
      int64_t like_count = 0;
      const auto likes = view_it->second.get_edges(message.vid());
      like_count = visible_degree(likes);
      deltas.add(creator.vid(), like_count);
    }
    return deltas.finish(creator_label_, key_alias_, count_alias_);
  }

 private:
  int32_t creator_alias_;
  int32_t message_alias_;
  label_t creator_label_;
  std::vector<LabelTriplet> likes_edges_;
  int32_t key_alias_;
  int32_t count_alias_;
  MaintenanceInputContract contract_;
};

class DeltaDegreeAggregateOpr : public IOperator {
 public:
  DeltaDegreeAggregateOpr(int32_t anchor_alias, label_t anchor_label,
                          int32_t key_alias, int32_t count_alias,
                          MaintenanceInputContract contract)
      : anchor_alias_(anchor_alias),
        anchor_label_(anchor_label),
        key_alias_(key_alias),
        count_alias_(count_alias),
        contract_(contract) {}

  std::string get_operator_name() const override {
    return "DeltaDegreeAggregateOpr";
  }

  std::optional<MaintenanceInputContract> get_maintenance_input_contract()
      const override {
    return contract_;
  }

  neug::result<Context> Eval(IStorageInterface&, const ParamsMap&,
                             Context&& ctx, OprTimer*) override {
    auto input = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(anchor_alias_));
    if (input == nullptr) {
      RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                          "DeltaDegreeAggregateOpr requires a vertex input"));
    }
    std::vector<vid_t> anchors;
    anchors.reserve(input->size());
    for (size_t i = 0; i < input->size(); ++i) {
      const auto vertex = input->get_vertex(i);
      if (vertex.label() != anchor_label_) {
        RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                            "DeltaDegreeAggregateOpr input label mismatch"));
      }
      anchors.push_back(vertex.vid());
    }
    if (!std::is_sorted(anchors.begin(), anchors.end())) {
      std::sort(anchors.begin(), anchors.end());
    }

    MSVertexColumnBuilder key_builder(anchor_label_);
    ValueColumnBuilder<int64_t> count_builder;
    key_builder.reserve(anchors.size());
    count_builder.reserve(anchors.size());
    for (size_t i = 0; i < anchors.size();) {
      const vid_t anchor = anchors[i];
      size_t j = i + 1;
      while (j < anchors.size() && anchors[j] == anchor) {
        ++j;
      }
      key_builder.push_back_vertex({anchor_label_, anchor});
      count_builder.push_back_opt(static_cast<int64_t>(j - i));
      i = j;
    }

    Context result;
    result.set(key_alias_, key_builder.finish());
    result.set(count_alias_, count_builder.finish());
    return result;
  }

 private:
  int32_t anchor_alias_;
  label_t anchor_label_;
  int32_t key_alias_;
  int32_t count_alias_;
  MaintenanceInputContract contract_;
};

}  // namespace

neug::result<OpBuildResultT> MaintenanceEventInputOprBuilder::Build(
    const Schema&, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& marker = plan.plan(op_idx).opr().maintenance_event_input();
  if (!ctx_meta.exist(marker.event_src_alias()) ||
      !ctx_meta.exist(marker.event_dst_alias()) ||
      !ctx_meta.exist(marker.event_rel_alias()) ||
      ctx_meta.get(marker.event_src_alias()) != DataType::VERTEX ||
      ctx_meta.get(marker.event_dst_alias()) != DataType::VERTEX ||
      ctx_meta.get(marker.event_rel_alias()) != DataType::EDGE) {
    RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                        "MaintenanceEventInput aliases do not match context"));
  }
  MaintenanceInputContract contract;
  return std::make_pair(std::make_unique<MaintenanceEventInputOpr>(contract),
                        ctx_meta);
}

neug::result<OpBuildResultT> DeltaCreatorLikesByLikesOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const int vertex_offset = has_get_v_ ? 1 : 0;
  const int expose_project_idx = op_idx + 2 + vertex_offset;
  const int sink_idx = expose_project_idx + 1;
  const int project_idx = sink_idx + 1;
  const int group_idx = project_idx + 1;
  if (group_idx >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& marker = plan.plan(op_idx).opr().maintenance_event_input();
  const auto& expand = plan.plan(op_idx + 1).opr().edge();
  const auto& project = plan.plan(project_idx).opr().project();
  const auto& group = plan.plan(group_idx).opr().group_by();
  (void)marker;
  if (!plan.plan(expose_project_idx).opr().has_project() ||
      !plan.plan(sink_idx).opr().has_sink() || !expand.has_v_tag() ||
      expand.direction() != physical::EdgeExpand_Direction_OUT ||
      expand.is_optional() || !is_plain_params(expand.params())) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int32_t creator_input_alias = -1;
  if (has_get_v_) {
    const auto& get_v = plan.plan(op_idx + 2).opr().vertex();
    if (!get_v.has_alias() || get_v.opt() != physical::GetV_VOpt_END ||
        !is_plain_params(get_v.params())) {
      return std::make_pair(nullptr, ContextMeta());
    }
    const int edge_alias = expand.has_alias() ? expand.alias().value() : -1;
    if (get_v.has_tag() && get_v.tag().value() != edge_alias) {
      return std::make_pair(nullptr, ContextMeta());
    }
    creator_input_alias = get_v.alias().value();
  } else {
    if (expand.expand_opt() != physical::EdgeExpand_ExpandOpt_VERTEX ||
        !expand.has_alias()) {
      return std::make_pair(nullptr, ContextMeta());
    }
    creator_input_alias = expand.alias().value();
  }

  int32_t group_input_alias = -1;
  int32_t key_alias = -1;
  int32_t count_alias = -1;
  if (!parse_sum_of_const_one_tail(project, group, group_input_alias,
                                   key_alias, count_alias) ||
      group_input_alias != creator_input_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto creator_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  if (creator_labels.empty() ||
      !std::all_of(creator_labels.begin(), creator_labels.end(),
                   [&](const auto& label) {
                     return edge_name_is(schema, label.edge_label,
                                         "HASCREATOR");
                   })) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const label_t creator_label = creator_labels.front().dst_label;
  if (!std::all_of(creator_labels.begin(), creator_labels.end(),
                   [&](const auto& label) {
                     return label.dst_label == creator_label;
                   }) ||
      !ctx_meta.exist(expand.v_tag().value()) ||
      ctx_meta.get(expand.v_tag().value()) != DataType::VERTEX) {
    return std::make_pair(nullptr, ContextMeta());
  }

  MaintenanceInputContract contract;
  contract.needs_event_src = expand.v_tag().value() == marker.event_src_alias();
  contract.needs_event_dst = expand.v_tag().value() == marker.event_dst_alias();
  contract.needs_event_rel = false;
  contract.needs_edge_identity = false;
  contract.needs_edge_properties = false;
  contract.preferred_order = MaintenanceInputOrder::kLogicalEventSrcVid;
  contract.emits_aggregated_delta = true;

  ContextMeta meta;
  meta.set(key_alias, DataType::VERTEX);
  meta.set(count_alias, DataType::INT64);
  VLOG(1) << "Fused BI6 LIKES-event creator-likes delta aggregate";
  return std::make_pair(
      std::make_unique<DeltaCreatorLikesByLikesOpr>(
          expand.v_tag().value(), creator_label, creator_labels, key_alias,
          count_alias, contract),
      std::move(meta));
}

neug::result<OpBuildResultT> DeltaCreatorLikesByCreatorOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const int vertex_offset = has_get_v_ ? 1 : 0;
  const int expose_project_idx = op_idx + 2 + vertex_offset;
  const int sink_idx = expose_project_idx + 1;
  const int project_idx = sink_idx + 1;
  const int group_idx = project_idx + 1;
  if (group_idx >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& marker = plan.plan(op_idx).opr().maintenance_event_input();
  const auto& expand = plan.plan(op_idx + 1).opr().edge();
  const auto& project = plan.plan(project_idx).opr().project();
  const auto& group = plan.plan(group_idx).opr().group_by();
  if (!plan.plan(expose_project_idx).opr().has_project() ||
      !plan.plan(sink_idx).opr().has_sink() || !expand.has_v_tag() ||
      expand.direction() != physical::EdgeExpand_Direction_IN ||
      expand.is_optional() || !is_plain_params(expand.params())) {
    return std::make_pair(nullptr, ContextMeta());
  }

  if (has_get_v_) {
    const auto& get_v = plan.plan(op_idx + 2).opr().vertex();
    const int edge_alias = expand.has_alias() ? expand.alias().value() : -1;
    if (!get_v.has_alias() || get_v.opt() != physical::GetV_VOpt_START ||
        !is_plain_params(get_v.params()) ||
        (get_v.has_tag() && get_v.tag().value() != edge_alias)) {
      return std::make_pair(nullptr, ContextMeta());
    }
  } else if (expand.expand_opt() != physical::EdgeExpand_ExpandOpt_VERTEX ||
             !expand.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int32_t group_input_alias = -1;
  int32_t key_alias = -1;
  int32_t count_alias = -1;
  if (!parse_sum_of_const_one_tail(project, group, group_input_alias,
                                   key_alias, count_alias)) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if (group_input_alias != marker.event_src_alias() &&
      group_input_alias != marker.event_dst_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto likes_labels =
      parse_label_triplets(plan.plan(op_idx + 1).meta_data(0));
  if (likes_labels.empty() ||
      !std::all_of(likes_labels.begin(), likes_labels.end(),
                   [&](const auto& label) {
                     return edge_name_is(schema, label.edge_label, "LIKES");
                   })) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const label_t creator_label =
      likes_labels.empty() ? 0 : likes_labels.front().src_label;
  if (!std::all_of(likes_labels.begin(), likes_labels.end(),
                   [&](const auto& label) {
                     return label.src_label == creator_label;
                   }) ||
      !ctx_meta.exist(group_input_alias) ||
      !ctx_meta.exist(expand.v_tag().value()) ||
      ctx_meta.get(group_input_alias) != DataType::VERTEX ||
      ctx_meta.get(expand.v_tag().value()) != DataType::VERTEX) {
    return std::make_pair(nullptr, ContextMeta());
  }

  MaintenanceInputContract contract;
  contract.needs_event_src =
      group_input_alias == marker.event_src_alias() ||
      expand.v_tag().value() == marker.event_src_alias();
  contract.needs_event_dst =
      group_input_alias == marker.event_dst_alias() ||
      expand.v_tag().value() == marker.event_dst_alias();
  contract.needs_event_rel = false;
  contract.needs_edge_identity = false;
  contract.needs_edge_properties = false;
  contract.preferred_order =
      group_input_alias == marker.event_src_alias()
          ? MaintenanceInputOrder::kLogicalEventSrcVid
          : MaintenanceInputOrder::kLogicalEventDstVid;
  contract.emits_aggregated_delta = true;

  ContextMeta meta;
  meta.set(key_alias, DataType::VERTEX);
  meta.set(count_alias, DataType::INT64);
  VLOG(1) << "Fused BI6 HASCREATOR-event creator-likes delta aggregate";
  return std::make_pair(
      std::make_unique<DeltaCreatorLikesByCreatorOpr>(
          group_input_alias, expand.v_tag().value(), creator_label,
          likes_labels, key_alias, count_alias, contract),
      std::move(meta));
}

neug::result<OpBuildResultT> DeltaDegreeAggregateOprBuilder::Build(
    const Schema&, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  if (op_idx + 2 >= plan.plan_size()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& marker = plan.plan(op_idx).opr().maintenance_event_input();
  const auto& project = plan.plan(op_idx + 1).opr().project();
  const auto& group = plan.plan(op_idx + 2).opr().group_by();
  if (!project.is_append() || project.mappings_size() != 1 ||
      group.mappings_size() != 1 || group.functions_size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if (marker.physical_src_label() == std::numeric_limits<uint32_t>::max() ||
      marker.physical_dst_label() == std::numeric_limits<uint32_t>::max() ||
      marker.physical_edge_label() == std::numeric_limits<uint32_t>::max()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  int32_t contribution_alias = -1;
  if (!is_const_one_projection(project.mappings(0), contribution_alias)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& group_key = group.mappings(0);
  const auto& sum = group.functions(0);
  if (!group_key.has_key() || !group_key.key().has_tag() ||
      group_key.key().has_property() || !group_key.has_alias() ||
      sum.aggregate() != physical::GroupBy_AggFunc_Aggregate_SUM ||
      sum.vars_size() != 1 || !sum.vars(0).has_tag() ||
      sum.vars(0).has_property() ||
      sum.vars(0).tag().id() != contribution_alias || !sum.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const int32_t anchor_alias = group_key.key().tag().id();
  label_t anchor_label = std::numeric_limits<label_t>::max();
  MaintenanceInputContract contract;
  contract.needs_event_src = false;
  contract.needs_event_dst = false;
  contract.needs_event_rel = false;
  contract.needs_edge_identity = false;
  contract.needs_edge_properties = false;
  contract.emits_aggregated_delta = true;
  if (anchor_alias == marker.event_src_alias()) {
    anchor_label = marker.logical_incoming() ? marker.physical_dst_label()
                                             : marker.physical_src_label();
    contract.needs_event_src = true;
    contract.preferred_order = MaintenanceInputOrder::kLogicalEventSrcVid;
  } else if (anchor_alias == marker.event_dst_alias()) {
    anchor_label = marker.logical_incoming() ? marker.physical_src_label()
                                             : marker.physical_dst_label();
    contract.needs_event_dst = true;
    contract.preferred_order = MaintenanceInputOrder::kLogicalEventDstVid;
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }

  if (!ctx_meta.exist(anchor_alias) ||
      ctx_meta.get(anchor_alias) != DataType::VERTEX) {
    return std::make_pair(nullptr, ContextMeta());
  }

  ContextMeta meta;
  meta.set(group_key.alias().value(), DataType::VERTEX);
  meta.set(sum.alias().value(), DataType::INT64);
  return std::make_pair(
      std::make_unique<DeltaDegreeAggregateOpr>(
          anchor_alias, anchor_label, group_key.alias().value(),
          sum.alias().value(), contract),
      std::move(meta));
}

}  // namespace neug::execution::ops
