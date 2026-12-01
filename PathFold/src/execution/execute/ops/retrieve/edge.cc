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

#include "neug/execution/execute/ops/retrieve/edge.h"

#include <algorithm>
#include <optional>

#include "neug/execution/common/operators/retrieve/edge_expand.h"
#include "neug/execution/common/edge_identity.h"
#include "neug/execution/expression/expr.h"
#include "neug/execution/expression/predicates.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/utils/property/types.h"

namespace neug {
class Schema;

namespace execution {
class OprTimer;

namespace ops {

namespace {
struct SourceTimestampRange {
  std::string property;
  DateTime lower, upper;
  bool lowerInclusive = false, upperInclusive = false;
};

std::optional<SourceTimestampRange> source_timestamp_range(
    const Schema& schema, const std::vector<LabelTriplet>& labels,
    const ::common::Expression& expression) {
  if (labels.size() != 1) return std::nullopt;
  std::vector<const ::common::ExprOpr*> terms;
  int depth = 0;
  for (const auto& term : expression.operators()) {
    if (term.has_brace()) {
      if (term.brace() == ::common::ExprOpr::LEFT_BRACE) ++depth;
      else if (term.brace() == ::common::ExprOpr::RIGHT_BRACE) --depth;
      else return std::nullopt;
      if (depth < 0) return std::nullopt;
    } else terms.push_back(&term);
  }
  if (depth || terms.size() != 7 || !terms[3]->has_logical() ||
      terms[3]->logical() != ::common::Logical::AND) return std::nullopt;
  const ::common::ExprOpr* properties[2];
  const ::common::ExprOpr* bounds[2];
  ::common::Logical comparisons[2];
  for (size_t i = 0; i < 2; ++i) {
    const size_t begin = 4 * i;
    if (!terms[begin + 1]->has_logical()) return std::nullopt;
    comparisons[i] = terms[begin + 1]->logical();
    properties[i] = terms[begin]; bounds[i] = terms[begin + 2];
    if (!properties[i]->has_var()) {
      std::swap(properties[i], bounds[i]);
      switch (comparisons[i]) {
      case ::common::Logical::LT: comparisons[i] = ::common::Logical::GT; break;
      case ::common::Logical::LE: comparisons[i] = ::common::Logical::GE; break;
      case ::common::Logical::GT: comparisons[i] = ::common::Logical::LT; break;
      case ::common::Logical::GE: comparisons[i] = ::common::Logical::LE; break;
      default: return std::nullopt;
      }
    }
    if (!properties[i]->has_var() || !bounds[i]->has_to_datetime()) return std::nullopt;
  }
  const auto& variable = properties[0]->var();
  if (variable.SerializeAsString() != properties[1]->var().SerializeAsString() ||
      !variable.has_property() || !variable.property().has_key() ||
      variable.property().key().item_case() != ::common::NameOrId::kName) return std::nullopt;
  auto lower = [](auto comparison) { return comparison == ::common::Logical::GT || comparison == ::common::Logical::GE; };
  auto upper = [](auto comparison) { return comparison == ::common::Logical::LT || comparison == ::common::Logical::LE; };
  const size_t lo = lower(comparisons[0]) ? 0 : 1, hi = 1 - lo;
  if (!lower(comparisons[lo]) || !upper(comparisons[hi])) return std::nullopt;
  const auto& label = labels.front();
  const auto names = schema.get_edge_property_names(label.src_label, label.dst_label, label.edge_label);
  const auto property = variable.property().key().name();
  const auto found = std::find(names.begin(), names.end(), property);
  if (found == names.end() || schema.get_edge_properties(label.src_label, label.dst_label,
          label.edge_label).at(found - names.begin()).id() != DataTypeId::kTimestampMs) return std::nullopt;
  return SourceTimestampRange{property, DateTime(bounds[lo]->to_datetime().datetime_str()),
      DateTime(bounds[hi]->to_datetime().datetime_str()),
      comparisons[lo] == ::common::Logical::GE, comparisons[hi] == ::common::Logical::LE};
}

struct SourceTimestampPredicate {
  static constexpr bool is_dummy = false;
  EdgeDataAccessor accessor;
  SourceTimestampRange range;
  bool operator()(label_t, vid_t, label_t, vid_t, label_t, Direction, const void* data) const {
    const auto value = accessor.get_data_from_ptr(data);
    if (value.type() != DataTypeId::kTimestampMs) return false;
    const auto timestamp = value.as_datetime().milli_second;
    return (range.lowerInclusive ? timestamp >= range.lower.milli_second : timestamp > range.lower.milli_second) &&
           (range.upperInclusive ? timestamp <= range.upper.milli_second : timestamp < range.upper.milli_second);
  }
};

// Whether any variable in `message`, at any depth (nested expressions
// included), reads the column tagged `alias`.
bool message_references_alias(const google::protobuf::Message& message, int alias) {
  if (const auto* variable = dynamic_cast<const ::common::Variable*>(&message))
    if (variable->has_tag() && variable->tag().has_id() && variable->tag().id() == alias) return true;
  const auto* reflection = message.GetReflection();
  std::vector<const google::protobuf::FieldDescriptor*> fields;
  reflection->ListFields(message, &fields);
  for (const auto* field : fields) {
    if (field->cpp_type() != google::protobuf::FieldDescriptor::CPPTYPE_MESSAGE) continue;
    if (field->is_repeated()) {
      for (int i = 0; i < reflection->FieldSize(message, field); ++i)
        if (message_references_alias(reflection->GetRepeatedMessage(message, field, i), alias))
          return true;
    } else if (message_references_alias(reflection->GetMessage(message, field), alias)) {
      return true;
    }
  }
  return false;
}

bool source_edge_unused(const physical::PhysicalPlan& plan, int index, int alias) {
  if (!plan.plan_size() || !plan.plan(0).opr().has_scan()) return false;
  const auto& scan = plan.plan(0).opr().scan();
  bool keyed = false;
  if (scan.has_idx_predicate())
    for (const auto& group : scan.idx_predicate().or_predicates())
      for (const auto& predicate : group.predicates())
        keyed |= predicate.has_param() && predicate.param().name() == "__neug_source_keys";
  const auto& edge = plan.plan(index).opr().edge();
  const auto& vertex = plan.plan(index + 1).opr().vertex();
  if (!keyed || edge.is_optional() || vertex.params().has_predicate() ||
      edge.params().has_limit() || vertex.params().has_limit() ||
      (edge.params().sample_ratio() != 0 && edge.params().sample_ratio() != 1) ||
      (vertex.params().sample_ratio() != 0 && vertex.params().sample_ratio() != 1) ||
      !edge.params().extra().empty() || !vertex.params().extra().empty()) return false;
  // Follow the flat source pipeline until a projection/group discards the
  // old context. Every intervening reader must leave this edge alias unused.
  // After that boundary aliases may be reused, so do not inspect later scopes.
  for (int i = index + 2; i < plan.plan_size(); ++i) {
    const auto& operation = plan.plan(i).opr();
    if (message_references_alias(operation, alias)) return false;
    if (operation.has_project()) {
      if (!operation.project().is_append()) return true;
    } else if (operation.has_group_by()) return true;
    else if (operation.has_edge()) {
      if (!operation.edge().has_v_tag() || operation.edge().v_tag().value() == alias) return false;
    } else if (operation.has_vertex()) {
      if (!operation.vertex().has_tag() || operation.vertex().tag().value() == alias) return false;
    } else if (!operation.has_select()) return false;
  }
  return false;
}
}  // namespace

class EdgeExpandEWithSourceRangeOpr : public IOperator {
 public:
  EdgeExpandEWithSourceRangeOpr(EdgeExpandParams params, SourceTimestampRange range,
                              std::unique_ptr<ExprBase> predicate, bool vertexOutput = false)
      : params_(std::move(params)), range_(std::move(range)), predicate_(std::move(predicate)), vertexOutput_(vertexOutput) {}
  std::string get_operator_name() const override {
    return vertexOutput_ ? "EdgeExpandVWithSourceRangeOpr" : "EdgeExpandEWithSourceRangeOpr";
  }
  result<Context> Eval(IStorageInterface& storage, const ParamsMap& parameters,
                       Context&& context, OprTimer*) override {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(storage);
    // Keyed maintenance keeps the original FILL execution path. Within a
    // source partition, read the nullable timestamp once for both bounds.
    if (parameters.contains("__neug_source_keys") && !params_.is_optional &&
        !context.get(params_.v_tag)->is_optional()) {
      const auto& label = params_.labels.front();
      SourceTimestampPredicate predicate{graph.GetEdgeDataAccessor(label.src_label,
          label.dst_label, label.edge_label, range_.property), range_};
      if (vertexOutput_) return EdgeExpand::expand_vertex(graph, std::move(context), params_, predicate);
      ScopedIncomingEdgeIdentityElision elide(params_.elide_incoming_identity || ScopedIncomingEdgeIdentityElision::active());
      return EdgeExpand::expand_edge(graph, std::move(context), params_, predicate);
    }
    GeneralPred predicate(predicate_->bind(&graph, parameters));
    EdgePredicate general(predicate);
    if (vertexOutput_) return EdgeExpand::expand_vertex(graph, std::move(context), params_, general);
    ScopedIncomingEdgeIdentityElision elide(params_.elide_incoming_identity || ScopedIncomingEdgeIdentityElision::active());
    return EdgeExpand::expand_edge(graph, std::move(context), params_, general);
  }
 private:
  EdgeExpandParams params_;
  SourceTimestampRange range_;
  std::unique_ptr<ExprBase> predicate_;
  bool vertexOutput_;
};

bool edge_expand_get_v_fusable(const physical::PhysicalPlan& plan, int idx,
                               const physical::PhysicalOpr_MetaData& meta) {
  const auto& ee_opr = plan.plan(idx).opr().edge();
  const auto& v_opr = plan.plan(idx + 1).opr().vertex();
  if (ee_opr.expand_opt() !=
          physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_EDGE &&
      ee_opr.expand_opt() !=
          physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX) {
    return false;
  }

  int alias = ee_opr.has_alias() ? ee_opr.alias().value() : -1;
  if (alias != -1 && !source_edge_unused(plan, idx, alias)) {
    if (idx + 2 < plan.plan_size() && plan.plan(idx + 2).opr().has_project()) {
      const auto& proj_opr = plan.plan(idx + 2).opr().project();
      if (proj_opr.is_append()) {
        return false;
      }
      // A non-append projection keeps only its mappings, so the edge column
      // is dead after it unless some mapping reads the alias. Search nested
      // expressions too: a computed mapping (CASE, functions) that never
      // reads the edge must not force edge materialization (TPC-H/BI plans
      // that read a named or index-derived relationship only for its far
      // endpoint).
      if (message_references_alias(proj_opr, alias)) {
        return false;
      }
    } else {
      return false;
    }
  }

  int tag = v_opr.has_tag() ? v_opr.tag().value() : -1;
  if (tag != alias && tag != -1) {
    return false;
  }

  Direction dir = parse_direction(ee_opr.direction());
  if (ee_opr.expand_opt() ==
      physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX) {
    if (v_opr.opt() == physical::GetV_VOpt::GetV_VOpt_ITSELF) {
      return true;
    }
  } else if (ee_opr.expand_opt() ==
             physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_EDGE) {
    if (dir == Direction::kOut &&
        v_opr.opt() == physical::GetV_VOpt::GetV_VOpt_END) {
      return true;
    }
    if (dir == Direction::kIn &&
        v_opr.opt() == physical::GetV_VOpt::GetV_VOpt_START) {
      return true;
    }
  }
  return false;
}

class EdgeExpandVWithEPCmpOpr : public IOperator {
 public:
  EdgeExpandVWithEPCmpOpr(const EdgeExpandParams& eep,
                          const SpecialPredicateConfig& config,
                          std::unique_ptr<ExprBase>&& pred)
      : eep_(eep), pred_(std::move(pred)), config_(config) {}

  std::string get_operator_name() const override {
    return "EdgeExpandVWithEPCmpOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    if ((!eep_.is_optional) &&
        (config_.ptype == SPPredicateType::kPropertyLT ||
         config_.ptype == SPPredicateType::kPropertyGT)) {
      const auto& param_value = config_.comparison_value(params);
      auto ret = EdgeExpand::expand_vertex_ep_cmp(graph, std::move(ctx), eep_,
                                                  param_value, config_.ptype);
      if (ret) {
        return ret.value();
      }
    }

    auto expr = pred_->bind(&graph, params);
    GeneralPred expr_wrapper(std::move(expr));
    EdgePredicate<GeneralPred> pred(expr_wrapper);
    return EdgeExpand::expand_vertex<decltype(pred)>(graph, std::move(ctx),
                                                     eep_, pred);
  }

 private:
  EdgeExpandParams eep_;
  std::unique_ptr<ExprBase> pred_;
  SpecialPredicateConfig config_;
};

class EdgeExpandVOpr : public IOperator {
 public:
  EdgeExpandVOpr(const EdgeExpandParams& eep, std::unique_ptr<ExprBase>&& pred)
      : eep_(eep), pred_(std::move(pred)) {}

  std::string get_operator_name() const override { return "EdgeExpandVOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);

    if (pred_ != nullptr) {
      auto expr = pred_->bind(&graph, params);
      GeneralPred expr_wrapper(std::move(expr));
      EdgePredicate pred(expr_wrapper);
      return EdgeExpand::expand_vertex<decltype(pred)>(graph, std::move(ctx),
                                                       eep_, pred);
    } else {
      return EdgeExpand::expand_vertex<DummyPred>(graph, std::move(ctx), eep_,
                                                  DummyPred());
    }
  }

 private:
  EdgeExpandParams eep_;
  std::unique_ptr<ExprBase> pred_;
};

class EdgeExpandEWithSPredOpr : public IOperator {
 public:
  EdgeExpandEWithSPredOpr(const EdgeExpandParams& eep,
                          const SpecialPredicateConfig& config,
                          std::unique_ptr<ExprBase>&& pred)
      : eep_(eep), config_(config), pred_(std::move(pred)) {}

  std::string get_operator_name() const override {
    return "EdgeExpandEWithSPredOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    ScopedIncomingEdgeIdentityElision elide(eep_.elide_incoming_identity || ScopedIncomingEdgeIdentityElision::active());
    // The typed edge expansion assumes a non-optional input and result.
    // Preserve the general evaluator's null and OPTIONAL semantics otherwise.
    const auto& value = config_.comparison_value(params);
    if (eep_.is_optional || ctx.get(eep_.v_tag)->is_optional() ||
        value.IsNull()) {
      auto expr = pred_->bind(&graph, params);
      GeneralPred expr_wrapper(std::move(expr));
      EdgePredicate pred(expr_wrapper);
      return EdgeExpand::expand_edge<decltype(pred)>(
          graph, std::move(ctx), eep_, pred);
    }
    return EdgeExpand::expand_edge_with_special_edge_predicate(
        graph, std::move(ctx), eep_, config_, value);
  }

 private:
  EdgeExpandParams eep_;
  SpecialPredicateConfig config_;
  std::unique_ptr<ExprBase> pred_;
};

class EdgeExpandEOpr : public IOperator {
 public:
  EdgeExpandEOpr(const EdgeExpandParams& eep, std::unique_ptr<ExprBase>&& pred)
      : eep_(eep), pred_(std::move(pred)) {}

  std::string get_operator_name() const override { return "EdgeExpandEOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    ScopedIncomingEdgeIdentityElision elide(eep_.elide_incoming_identity || ScopedIncomingEdgeIdentityElision::active());
    if (pred_ == nullptr) {
      return EdgeExpand::expand_edge(graph, std::move(ctx), eep_, DummyPred());
    } else {
      auto expr = pred_->bind(&graph, params);
      GeneralPred expr_wrapper(std::move(expr));
      EdgePredicate pred(expr_wrapper);
      return EdgeExpand::expand_edge<decltype(pred)>(graph, std::move(ctx),
                                                     eep_, pred);
    }
  }

 private:
  EdgeExpandParams eep_;
  std::unique_ptr<ExprBase> pred_;
};

class EdgeExpandVWithSPVertexPredOpr : public IOperator {
 public:
  EdgeExpandVWithSPVertexPredOpr(const EdgeExpandParams& eep,
                                 const SpecialPredicateConfig& config)
      : eep_(eep), config_(config) {}

  std::string get_operator_name() const override {
    return "EdgeExpandVWithSPVertexPredOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return EdgeExpand::expand_vertex_with_special_vertex_predicate(
        graph, std::move(ctx), eep_, config_, params);
  }

 private:
  EdgeExpandParams eep_;
  SpecialPredicateConfig config_;
};

namespace {
// Only local property/literal/parameter boolean expressions qualify. Exclude
// functions (including volatile functions) and all record-dependent values.
bool memoizable_vertex_predicate(const common::Expression& expression) {
  bool property = false;
  for (const auto& op : expression.operators()) {
    if (op.has_var()) {
      if (!op.var().has_property() || !op.var().property().has_key()) return false;
      property = true;
    } else if (!op.has_const_() && !op.has_param() && !op.has_logical() &&
               !op.has_brace() && !op.has_to_datetime()) return false;
  }
  return property;
}

class MemoizedVertexPredicate {
 public:
  static constexpr bool is_dummy = false;
  MemoizedVertexPredicate(const GeneralPred& predicate, label_t label, size_t size)
      : predicate_(predicate), label_(label), values_(size, -1) {}
  bool operator()(label_t label, vid_t vertex) const {
    if (label != label_ || vertex >= values_.size()) return predicate_(label, vertex);
    auto& value = values_[vertex];
    if (value < 0) value = predicate_(label, vertex) ? 1 : 0;
    return value != 0;
  }
 private:
  const GeneralPred& predicate_;
  label_t label_;
  mutable std::vector<int8_t> values_;
};
}  // namespace

class EdgeExpandVWithGPVertexPredOpr : public IOperator {
 public:
  EdgeExpandVWithGPVertexPredOpr(const EdgeExpandParams& eep,
                                 std::unique_ptr<ExprBase>&& pred,
                                 std::optional<label_t> memo_label)
      : eep_(eep), pred_(std::move(pred)), memo_label_(memo_label) {}
  std::string get_operator_name() const override {
    return "EdgeExpandVWithGPVertexPredOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto expr = pred_->bind(&graph, params);
    GeneralPred expr_wrapper(std::move(expr));
    const auto* disabled = std::getenv("NEUG_DISABLE_VERTEX_PREDICATE_MEMO");
    if (memo_label_ && ctx.row_num() >= 512 &&
        !(disabled && std::string_view(disabled) == "1")) {
      const auto size = graph.GetVertexSet(*memo_label_).size();
      // Bound allocation and keep tiny/sparse lookups on the ordinary path.
      if (size <= 1000000 && size <= ctx.row_num() * 4) {
        MemoizedVertexPredicate memo(expr_wrapper, *memo_label_, size);
        EdgeNbrPredicate<MemoizedVertexPredicate> pred(memo);
        VLOG(1) << "Memoized deterministic neighbor predicate within one expansion";
        return EdgeExpand::expand_vertex<EdgeNbrPredicate<MemoizedVertexPredicate>>(
            graph, std::move(ctx), eep_, pred);
      }
    }
    EdgeNbrPredicate vpred(expr_wrapper);
    return EdgeExpand::expand_vertex<EdgeNbrPredicate<GeneralPred>>(
        graph, std::move(ctx), eep_, vpred);
  }

 private:
  EdgeExpandParams eep_;
  std::unique_ptr<ExprBase> pred_;
  std::optional<label_t> memo_label_;
};

class EdgeExpandDegreeOpr : public IOperator {
 public:
  EdgeExpandDegreeOpr(const EdgeExpandParams& eep) : eep_(eep) {}

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return EdgeExpand::expand_degree(graph, std::move(ctx), eep_);
  }

  std::string get_operator_name() const override {
    return "EdgeExpandDegreeOpr";
  }

 private:
  EdgeExpandParams eep_;
};

neug::result<OpBuildResultT> EdgeExpandOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  int alias = -1;
  if (plan.plan(op_idx).opr().edge().has_alias()) {
    alias = plan.plan(op_idx).opr().edge().alias().value();
  }
  ContextMeta meta = ctx_meta;

  auto opr = plan.plan(op_idx).opr().edge();
  int v_tag = opr.has_v_tag() ? opr.v_tag().value() : -1;
  Direction dir = parse_direction(opr.direction());
  bool is_optional = opr.is_optional();
  if (!opr.has_params()) {
    LOG(ERROR) << "EdgeExpandOprBuilder::Build: query_params is empty";
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& query_params = opr.params();
  EdgeExpandParams eep;
  eep.v_tag = v_tag;
  eep.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
  eep.dir = dir;
  eep.alias = alias;
  eep.is_optional = is_optional;
  eep.elide_incoming_identity = opr.elide_incoming_identity();
  if (opr.expand_opt() == physical::EdgeExpand_ExpandOpt_VERTEX) {
    meta.set(alias, DataType::VERTEX);
    if (query_params.has_predicate()) {
      SpecialPredicateConfig config;
      auto pred =
          parse_expression(query_params.predicate(), ctx_meta, VarType::kEdge);
      if (is_special_edge_predicate(schema, eep.labels,
                                    query_params.predicate(), config)) {
        return std::make_pair(std::make_unique<EdgeExpandVWithEPCmpOpr>(
                                  eep, config, std::move(pred)),
                              meta);
      }
      return std::make_pair(
          std::make_unique<EdgeExpandVOpr>(eep, std::move(pred)), meta);

    } else {
      return std::make_pair(std::make_unique<EdgeExpandVOpr>(eep, nullptr),
                            meta);
    }
  } else if (opr.expand_opt() == physical::EdgeExpand_ExpandOpt_EDGE) {
    meta.set(alias, DataType::EDGE);
    if (query_params.has_predicate()) {
      if (auto range = source_timestamp_range(schema, eep.labels, query_params.predicate()))
        return std::make_pair(std::make_unique<EdgeExpandEWithSourceRangeOpr>(
            eep, std::move(*range), parse_expression(query_params.predicate(), ctx_meta, VarType::kEdge)), meta);
      SpecialPredicateConfig config;
      if (is_special_edge_predicate(schema, eep.labels,
                                    query_params.predicate(), config)) {
        auto pred = parse_expression(query_params.predicate(), ctx_meta,
                                     VarType::kEdge);
        return std::make_pair(
            std::make_unique<EdgeExpandEWithSPredOpr>(eep, config,
                                                     std::move(pred)),
            meta);
      } else {
        auto pred = parse_expression(query_params.predicate(), ctx_meta,
                                     VarType::kEdge);
        return std::make_pair(
            std::make_unique<EdgeExpandEOpr>(eep, std::move(pred)), meta);
      }
    } else {
      return std::make_pair(std::make_unique<EdgeExpandEOpr>(eep, nullptr),
                            meta);
    }
  } else if (opr.expand_opt() == physical::EdgeExpand_ExpandOpt_DEGREE) {
    meta.set(alias, DataType::INT64);
    if (query_params.has_predicate()) {
      LOG(ERROR)
          << "EdgeExpandOprBuilder::Build: expand_opt is DEGREE with predicate"
          << opr.DebugString();
      return std::make_pair(nullptr, ContextMeta());
    } else {
      return std::make_pair(std::make_unique<EdgeExpandDegreeOpr>(eep), meta);
    }
  }
  return std::make_pair(nullptr, ContextMeta());
}

neug::result<OpBuildResultT> EdgeExpandGetVOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  if (edge_expand_get_v_fusable(plan, op_idx, plan.plan(op_idx).meta_data(0))) {
    int alias = -1;
    if (plan.plan(op_idx + 1).opr().vertex().has_alias()) {
      alias = plan.plan(op_idx + 1).opr().vertex().alias().value();
    }
    ContextMeta meta = ctx_meta;
    meta.set(alias, DataType::VERTEX);
    const auto& ee_opr = plan.plan(op_idx).opr().edge();
    const auto& v_opr = plan.plan(op_idx + 1).opr().vertex();
    auto vtables = parse_tables(v_opr.params());

    int v_tag = ee_opr.has_v_tag() ? ee_opr.v_tag().value() : -1;
    Direction dir = parse_direction(ee_opr.direction());
    bool is_optional = ee_opr.is_optional();
    if (!ee_opr.has_params()) {
      LOG(ERROR) << "EdgeExpandGetVOprBuilder::Build: query_params is empty"
                 << ee_opr.DebugString();
      return std::make_pair(nullptr, ContextMeta());
    }
    const auto& query_params = ee_opr.params();
    if (ee_opr.expand_opt() !=
            physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_EDGE &&
        ee_opr.expand_opt() !=
            physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX) {
      LOG(ERROR) << "EdgeExpandGetVOprBuilder::Build: expand_opt is not EDGE "
                    "or VERTEX"
                 << ee_opr.DebugString();
      return std::make_pair(nullptr, ContextMeta());
    }

    EdgeExpandParams eep;
    eep.v_tag = v_tag;
    eep.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
    std::vector<LabelTriplet> filtered_labels;
    for (auto label : eep.labels) {
      if (dir == Direction::kOut &&
          std::find(vtables.begin(), vtables.end(), label.dst_label) !=
              vtables.end()) {
        filtered_labels.push_back(label);
      } else if (dir == Direction::kIn &&
                 std::find(vtables.begin(), vtables.end(), label.src_label) !=
                     vtables.end()) {
        filtered_labels.push_back(label);
      } else if (dir == Direction::kBoth) {
        if (std::find(vtables.begin(), vtables.end(), label.src_label) !=
                vtables.end() &&
            std::find(vtables.begin(), vtables.end(), label.dst_label) !=
                vtables.end()) {
          filtered_labels.push_back(label);
        } else if ((std::find(vtables.begin(), vtables.end(),
                              label.src_label) != vtables.end()) ||
                   (std::find(vtables.begin(), vtables.end(),
                              label.dst_label) != vtables.end())) {
          return std::make_pair(nullptr, ContextMeta());
        }
      }
    }
    eep.labels = filtered_labels;
    eep.dir = dir;
    eep.alias = alias;
    eep.is_optional = is_optional;
    eep.elide_incoming_identity = ee_opr.elide_incoming_identity();
    if (!v_opr.params().has_predicate()) {
      if (query_params.has_predicate()) {
        auto expr = parse_expression(query_params.predicate(), ctx_meta,
                                     VarType::kEdge);
        if (auto range = source_timestamp_range(schema, eep.labels, query_params.predicate()))
          return std::make_pair(std::make_unique<EdgeExpandEWithSourceRangeOpr>(
              eep, std::move(*range), std::move(expr), true), meta);
        SpecialPredicateConfig config;
        if (is_special_edge_predicate(schema, eep.labels,
                                      query_params.predicate(), config)) {
          return std::make_pair(std::make_unique<EdgeExpandVWithEPCmpOpr>(
                                    eep, config, std::move(expr)),
                                meta);
        }
        return std::make_pair(
            std::make_unique<EdgeExpandVOpr>(eep, std::move(expr)), meta);
      } else {
        return std::make_pair(std::make_unique<EdgeExpandVOpr>(eep, nullptr),
                              meta);
      }
    }

    if (query_params.has_predicate()) {
      return std::make_pair(nullptr, meta);
    } else {
      SpecialPredicateConfig config;
      const auto& vertex_labels = parse_tables(v_opr.params());
      if (is_special_vertex_predicate(schema, vertex_labels,
                                      v_opr.params().predicate(), config)) {
        return std::make_pair(
            std::make_unique<EdgeExpandVWithSPVertexPredOpr>(eep, config),
            meta);

      } else {
        auto expr = parse_expression(v_opr.params().predicate(), ctx_meta,
                                     VarType::kVertex);
        return std::make_pair(std::make_unique<EdgeExpandVWithGPVertexPredOpr>(
                                  eep, std::move(expr),
                                  vertex_labels.size() == 1 && memoizable_vertex_predicate(v_opr.params().predicate())
                                      ? std::optional<label_t>(vertex_labels.front()) : std::nullopt),
                              meta);
      }
    }
  }
  return std::make_pair(nullptr, ContextMeta());
}
}  // namespace ops

}  // namespace execution
}  // namespace neug
