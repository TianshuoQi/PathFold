/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "neug/execution/execute/ops/batch/batch_update_edge.h"

#include <algorithm>
#include <optional>

#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/expression/expr.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/utils/pb_utils.h"

namespace neug {

namespace execution {
namespace ops {

namespace {

bool has_query_restriction(const algebra::QueryParams& params) {
  const double sample_ratio = params.sample_ratio();
  return params.has_predicate() || params.has_limit() || !params.extra().empty() ||
         (sample_ratio != 0.0 && sample_ratio != 1.0);
}

bool supports_constant_batch_type(DataTypeId type) {
  return type == DataTypeId::kInt32 || type == DataTypeId::kInt64 ||
         type == DataTypeId::kDouble;
}

Property edge_update_value_to_property(const Value& value) {
  if (value.type().id() == DataTypeId::kEmpty)
    return Property{};
  // Edge SET accepts the same stored scalar types as vertex SET and edge
  // creation, including temporal/Boolean predicates watched by FILL views.
  return value_to_property(value);
}

std::optional<LabelTriplet> match_full_edge_constant_update(
    const Schema& schema, const physical::PhysicalPlan& plan, int op_idx) {
  using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
  if (op_idx != 3 ||
      plan.plan(0).opr().op_kind_case() != OpKind::kScan ||
      plan.plan(1).opr().op_kind_case() != OpKind::kEdge ||
      plan.plan(2).opr().op_kind_case() != OpKind::kVertex) {
    return std::nullopt;
  }

  const auto& scan = plan.plan(0).opr().scan();
  const auto& edge = plan.plan(1).opr().edge();
  const auto& vertex = plan.plan(2).opr().vertex();
  const auto& set_edge = plan.plan(op_idx).opr().set_edge();
  if (!scan.has_params() || !edge.has_params() || !vertex.has_params() ||
      scan.scan_opt() != physical::Scan::VERTEX || scan.has_idx_predicate() ||
      scan.is_count_only() || has_query_restriction(scan.params()) ||
      edge.expand_opt() != physical::EdgeExpand::EDGE || edge.is_optional() ||
      has_query_restriction(edge.params()) ||
      has_query_restriction(vertex.params()) ||
      plan.plan(1).meta_data_size() == 0 || set_edge.entries().empty()) {
    return std::nullopt;
  }

  const auto labels = parse_label_triplets(plan.plan(1).meta_data(0));
  const auto scan_tables = parse_tables(scan.params());
  const auto vertex_tables = parse_tables(vertex.params());
  if (labels.size() != 1 || scan_tables.size() != 1 ||
      vertex_tables.size() != 1) {
    return std::nullopt;
  }
  const auto label = labels.front();
  const int scan_alias = scan.has_alias() ? scan.alias().value() : -1;
  const int edge_alias = edge.has_alias() ? edge.alias().value() : -1;
  if ((edge.has_v_tag() && scan_alias != edge.v_tag().value()) ||
      (vertex.has_tag() && edge_alias != vertex.tag().value())) {
    return std::nullopt;
  }

  const auto direction = parse_direction(edge.direction());
  const auto vertex_opt = parse_opt(vertex.opt());
  const bool forward =
      direction == Direction::kOut && vertex_opt == VOpt::kEnd &&
      scan_tables.front() == label.src_label &&
      vertex_tables.front() == label.dst_label;
  const bool backward =
      direction == Direction::kIn && vertex_opt == VOpt::kStart &&
      scan_tables.front() == label.dst_label &&
      vertex_tables.front() == label.src_label;
  if (!forward && !backward) {
    return std::nullopt;
  }

  const auto property_names = schema.get_edge_property_names(
      label.src_label, label.dst_label, label.edge_label);
  const auto property_types = schema.get_edge_properties(
      label.src_label, label.dst_label, label.edge_label);
  for (const auto& entry : set_edge.entries()) {
    if (!entry.edge_binding().has_tag() ||
        entry.edge_binding().tag().item_case() != common::NameOrId::kId ||
        entry.edge_binding().tag().id() != edge_alias ||
        !entry.property_mapping().property().has_key() ||
        !entry.property_mapping().has_data() ||
        entry.property_mapping().data().operators_size() != 1) {
      return std::nullopt;
    }
    const auto& expression = entry.property_mapping().data().operators(0);
    if (!expression.has_const_() && !expression.has_param()) {
      return std::nullopt;
    }
    if (expression.has_const_() &&
        expression.const_().item_case() == common::Value::kNone) {
      return std::nullopt;
    }
    const auto& property_name =
        entry.property_mapping().property().key().name();
    auto property_it =
        std::find(property_names.begin(), property_names.end(), property_name);
    if (property_it == property_names.end()) {
      return std::nullopt;
    }
    const size_t property_id =
        static_cast<size_t>(std::distance(property_names.begin(), property_it));
    if (!supports_constant_batch_type(property_types[property_id].id())) {
      return std::nullopt;
    }
  }
  return label;
}

}  // namespace

/**
 * @brief UpdateEdgeOpr is used to update edge properties in batch.
 */
class UpdateEdgeOpr : public IOperator {
 public:
  using edge_data_t =
      std::tuple<int32_t, std::string,
                 std::unique_ptr<ExprBase>>;  // tag_id, property_name, value
  using edge_data_vec_t = std::vector<edge_data_t>;

  UpdateEdgeOpr(edge_data_vec_t&& edge_data,
                std::optional<LabelTriplet> full_constant_update)
      : edge_data_(std::move(edge_data)),
        full_constant_update_(std::move(full_constant_update)) {}

  std::string get_operator_name() const override {
    return full_constant_update_.has_value()
               ? "BatchUpdateEdgePropertiesOpr"
               : "UpdateEdgeOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph, const ParamsMap& params,
                             Context&& ctx, OprTimer* timer) override;

 private:
  edge_data_vec_t edge_data_;
  std::optional<LabelTriplet> full_constant_update_;
};

neug::result<Context> UpdateEdgeOpr::Eval(IStorageInterface& graph_interface,
                                          const ParamsMap& params,
                                          Context&& ctx, OprTimer* timer) {
  auto& graph = dynamic_cast<StorageUpdateInterface&>(graph_interface);
  VLOG(10) << "Executing UpdateEdgeOpr with " << edge_data_.size()
           << " entries.";
  auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph_interface);
  if (full_constant_update_.has_value() && ap_graph != nullptr) {
    std::vector<std::string> property_names;
    std::vector<Property> values;
    property_names.reserve(edge_data_.size());
    values.reserve(edge_data_.size());
    for (const auto& entry : edge_data_) {
      property_names.emplace_back(std::get<1>(entry));
      auto expression = std::get<2>(entry)->bind(&graph, params);
      if (expression == nullptr) {
        THROW_RUNTIME_ERROR("Failed to bind constant edge update expression");
      }
      const auto& record_expression = expression->Cast<RecordExprBase>();
      auto value = edge_update_value_to_property(
          record_expression.eval_record(ctx, 0));
      if (value.type() == DataTypeId::kEmpty) {
        values.clear();
        break;
      }
      values.emplace_back(std::move(value));
    }

    if (!values.empty()) {
      size_t requested_worker_count = 1;
      auto thread_it = params.find(kInternalNumThreadsParam);
      if (thread_it != params.end()) {
        requested_worker_count = static_cast<size_t>(
            std::max(1, thread_it->second.GetValue<int32_t>()));
      }
      const auto& label = *full_constant_update_;
      auto status = ap_graph->BatchUpdateEdgePropertiesConstant(
          label.src_label, label.dst_label, label.edge_label, property_names,
          values, requested_worker_count);
      if (!status.ok()) {
        RETURN_ERROR(status);
      }
      return neug::result<Context>(std::move(ctx));
    }
  }

  for (const auto& entry : edge_data_) {
    auto tag_id = std::get<0>(entry);
    const auto& prop_name = std::get<1>(entry);
    const auto& expression = std::get<2>(entry);

    auto col = ctx.get(tag_id);
    if (!col) {
      LOG(ERROR) << "Column " << tag_id << " not found in context.";
      THROW_RUNTIME_ERROR("Column " + std::to_string(tag_id) +
                          " not found in context.");
    }
    auto edge_col = std::dynamic_pointer_cast<IEdgeColumn>(col);
    if (!edge_col) {
      LOG(ERROR) << "Column " << tag_id << " is not an edge column.";
      THROW_RUNTIME_ERROR("Column " + std::to_string(tag_id) +
                          " is not an edge column.");
    }

    auto expr = expression->bind(&graph, params);
    const auto& expr_ref = expr->Cast<RecordExprBase>();
    for (size_t ind = 0; ind < edge_col->size(); ++ind) {
      auto value = expr_ref.eval_record(ctx, ind);
      auto er = edge_col->get_edge(ind);
      auto label_id = er.label.edge_label;
      auto src_label = er.label.src_label;
      auto dst_label = er.label.dst_label;
      auto property_names = graph.schema().get_edge_property_names(
          src_label, dst_label, label_id);
      int col_id = -1;
      for (size_t i = 0; i < property_names.size(); ++i) {
        if (property_names[i] == prop_name) {
          col_id = static_cast<int>(i);
          break;
        }
      }
      if (col_id == -1) {
        LOG(ERROR) << "Property " << prop_name
                   << " does not exist for edge label "
                   << static_cast<int>(label_id);
        THROW_RUNTIME_ERROR(
            "Property " + prop_name +
            " does not exist for edge label: " + std::to_string(label_id));
      }
      Property prop = edge_update_value_to_property(value);
      auto oe_view =
          graph.GetGenericOutgoingGraphView(src_label, dst_label, label_id);
      auto ie_view =
          graph.GetGenericIncomingGraphView(dst_label, src_label, label_id);
      auto prop_types =
          graph.schema().get_edge_properties(src_label, dst_label, label_id);
      auto offset_pair =
          record_to_csr_offset_pair(oe_view, ie_view, er, prop_types);
      graph.UpdateEdgeProperty(src_label, er.src, dst_label, er.dst, label_id,
                               offset_pair.first, offset_pair.second, col_id,
                               prop);
    }
  }
  return neug::result<Context>(std::move(ctx));
}

neug::result<OpBuildResultT> UpdateEdgeOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta meta = ctx_meta;
  const auto& opr = plan.plan(op_idx).opr().set_edge();
  typename UpdateEdgeOpr::edge_data_vec_t edge_data_vec;
  for (const auto& entry : opr.entries()) {
    auto& edge_binding = entry.edge_binding();
    if (!edge_binding.has_tag()) {
      LOG(ERROR) << "Edge binding must have a tag.";
      THROW_RUNTIME_ERROR("Edge binding must have a tag.");
    }
    CHECK(edge_binding.tag().item_case() == common::NameOrId::ItemCase::kId)
        << "Edge binding tag must be an ID.";
    auto tag_id = edge_binding.tag().id();
    const auto& prop_mapping = entry.property_mapping();
    if (!prop_mapping.property().has_key()) {
      THROW_RUNTIME_ERROR(
          "Setting edge property without key is not supported.");
    }
    auto expr =
        parse_expression(prop_mapping.data(), ctx_meta, VarType::kRecord);
    edge_data_vec.emplace_back(tag_id, prop_mapping.property().key().name(),
                               std::move(expr));
  }
  auto full_constant_update =
      match_full_edge_constant_update(schema, plan, op_idx);
  return std::make_pair(
      std::make_unique<UpdateEdgeOpr>(std::move(edge_data_vec),
                                      std::move(full_constant_update)),
      meta);
}

}  // namespace ops

}  // namespace execution

}  // namespace neug
