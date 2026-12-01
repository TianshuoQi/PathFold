/**
 * Copyright 2026 The PathFold Authors.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
#include "../maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;

namespace {


constexpr int32_t kFinalizerRuntimeStateTag = 0;

void RemapFinalizerStateTag(::common::Expression& expression) {
  for (auto& operation : *expression.mutable_operators()) {
    switch (operation.item_case()) {
    case ::common::ExprOpr::kVar:
      if (operation.var().tag().id() ==
          static_cast<int32_t>(catalog::kFillAggregateStateTag)) {
        operation.mutable_var()->mutable_tag()->set_id(
            kFinalizerRuntimeStateTag);
      }
      break;
    case ::common::ExprOpr::kCase:
      for (auto& branch :
           *operation.mutable_case_()->mutable_when_then_expressions()) {
        RemapFinalizerStateTag(*branch.mutable_when_expression());
        RemapFinalizerStateTag(*branch.mutable_then_result_expression());
      }
      RemapFinalizerStateTag(
          *operation.mutable_case_()->mutable_else_result_expression());
      break;
    case ::common::ExprOpr::kToTuple:
      for (auto& field : *operation.mutable_to_tuple()->mutable_fields())
        RemapFinalizerStateTag(field);
      break;
    case ::common::ExprOpr::kScalarFunc:
      for (auto& argument :
           *operation.mutable_scalar_func()->mutable_parameters())
        RemapFinalizerStateTag(argument);
      break;
    default:
      break;
    }
  }
}
}  // namespace

namespace fill_detail {


// ---------------------------------------------------------------------------
// Phase E staging profile (NEUG_FILL_MAINTENANCE_PROFILE=1). Counters are
// file-local so no header/API changes are needed for diagnosis.
// ---------------------------------------------------------------------------

bool FillMaintenanceProfileEnabled() {
  return neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
}

FillMaintenanceProfile g_fill_maintenance_profile;

std::optional<PhysicalEdgeIdentity> ResolvePhysicalEdgeIdentity(
    PropertyGraph& graph, timestamp_t ts, const execution::EdgeRecord& edge) {
  PhysicalEdgeIdentity identity{edge.label.edge_label, edge.label.src_label,
                                edge.label.dst_label, edge.src, edge.dst,
                                edge.oe_offset, edge.ie_offset, edge.prop};
  if (identity.oeOffset >= 0) {
    return identity;
  }

  auto adjacency = graph.GetGenericOutgoingGraphView(
                            identity.srcLabel, identity.dstLabel,
                            identity.edgeLabel, ts)
                       .get_edges(identity.src);
  std::optional<PhysicalEdgeIdentity> soleCandidate;
  size_t endpointMatches = 0;
  for (auto it = adjacency.begin(); it != adjacency.end(); ++it) {
    if (it.get_vertex() != identity.dst) {
      continue;
    }
    // EdgeExpand keeps the storage payload pointer in EdgeRecord. It is unique
    // even for property-free and parallel edges because it points into the
    // concrete CSR entry.
    ++endpointMatches;
    soleCandidate = identity;
    soleCandidate->oeOffset = it.get_offset();
    soleCandidate->propertyData = it.get_data_ptr();
    if (edge.prop == nullptr || edge.prop != it.get_data_ptr()) {
      continue;
    }
    identity.oeOffset = it.get_offset();
    identity.propertyData = it.get_data_ptr();
    return identity;
  }
  if (endpointMatches == 1)
    return soleCandidate;
  return std::nullopt;
}

// Pipeline operators receive the read facade rather than PropertyGraph and a
// timestamp separately. Keep identity recovery identical to the host-side
// fallback above so incoming expansions and parallel edges use the same
// canonical outgoing-CSR identity.
std::optional<PhysicalEdgeIdentity> ResolvePhysicalEdgeIdentity(
    StorageReadInterface& graph, const execution::EdgeRecord& edge) {
  PhysicalEdgeIdentity identity{edge.label.edge_label, edge.label.src_label,
                                edge.label.dst_label, edge.src, edge.dst,
                                edge.oe_offset, edge.ie_offset, edge.prop};
  if (identity.oeOffset >= 0) {
    return identity;
  }

  auto adjacency =
      graph
          .GetGenericOutgoingGraphView(identity.srcLabel, identity.dstLabel,
                                       identity.edgeLabel)
          .get_edges(identity.src);
  std::optional<PhysicalEdgeIdentity> soleCandidate;
  size_t endpointMatches = 0;
  for (auto it = adjacency.begin(); it != adjacency.end(); ++it) {
    if (it.get_vertex() != identity.dst) {
      continue;
    }
    ++endpointMatches;
    soleCandidate = identity;
    soleCandidate->oeOffset = it.get_offset();
    soleCandidate->propertyData = it.get_data_ptr();
    if (edge.prop == nullptr || edge.prop != it.get_data_ptr()) {
      continue;
    }
    identity.oeOffset = it.get_offset();
    identity.propertyData = it.get_data_ptr();
    return identity;
  }
  if (endpointMatches == 1)
    return soleCandidate;
  return std::nullopt;
}
}  // namespace fill_detail

namespace {


// Recursively collect referenced variable tags (pattern-node positions) from
// a serialized AST. Variable tokens live not only at the top level of the
// operator list but also inside nested Case / ToTuple / ScalarFunction
// payloads (e.g. the IC14 CASE nests a second CASE in its THEN branch), so a
// flat scan would miss them and produce an empty ContextMeta — which makes
// parse_expression throw (out_of_range) for every nested variable.
void CollectAstTags(const ::common::Expression& expr,
                    std::vector<uint32_t>& tags) {
  for (const auto& opr : expr.operators()) {
    switch (opr.item_case()) {
    case ::common::ExprOpr::kVar: {
      uint32_t tag = static_cast<uint32_t>(opr.var().tag().id());
      if (std::find(tags.begin(), tags.end(), tag) == tags.end()) {
        tags.push_back(tag);
      }
      break;
    }
    case ::common::ExprOpr::kCase: {
      const auto& caseOp = opr.case_();
      for (const auto& whenThen : caseOp.when_then_expressions()) {
        CollectAstTags(whenThen.when_expression(), tags);
        CollectAstTags(whenThen.then_result_expression(), tags);
      }
      CollectAstTags(caseOp.else_result_expression(), tags);
      break;
    }
    case ::common::ExprOpr::kToTuple: {
      for (const auto& field : opr.to_tuple().fields()) {
        CollectAstTags(field, tags);
      }
      break;
    }
    case ::common::ExprOpr::kScalarFunc: {
      for (const auto& param : opr.scalar_func().parameters()) {
        CollectAstTags(param, tags);
      }
      break;
    }
    default:
      break;
    }
  }
}

void CollectAstPropertyRefs(const ::common::Expression& expr,
                            const Schema& schema,
                            const std::vector<std::vector<label_t>>& nodeLabels,
                            std::vector<std::tuple<uint32_t, label_t, int>>& refs) {
  for (const auto& opr : expr.operators()) {
    switch (opr.item_case()) {
    case ::common::ExprOpr::kVar: {
      const auto& var = opr.var();
      if (!var.has_property() || !var.property().has_key() ||
          var.property().key().name().empty()) {
        break;
      }
      uint32_t pos = static_cast<uint32_t>(var.tag().id());
      if (pos >= nodeLabels.size())
        break;
      for (const auto label : nodeLabels[pos]) {
        try {
          int propId = schema.get_vertex_schema(label)
                           ->get_property_index(var.property().key().name());
          const auto ref = std::tuple<uint32_t, label_t, int>{pos, label, propId};
          if (propId >= 0 &&
              std::find(refs.begin(), refs.end(), ref) == refs.end())
            refs.push_back(ref);
        } catch (const std::exception&) {
          // The property is absent from this concrete label.
        }
      }
      break;
    }
    case ::common::ExprOpr::kCase: {
      const auto& caseOp = opr.case_();
      for (const auto& whenThen : caseOp.when_then_expressions()) {
        CollectAstPropertyRefs(whenThen.when_expression(), schema, nodeLabels,
                               refs);
        CollectAstPropertyRefs(whenThen.then_result_expression(), schema,
                               nodeLabels, refs);
      }
      CollectAstPropertyRefs(caseOp.else_result_expression(), schema,
                             nodeLabels, refs);
      break;
    }
    case ::common::ExprOpr::kToTuple:
      for (const auto& field : opr.to_tuple().fields())
        CollectAstPropertyRefs(field, schema, nodeLabels, refs);
      break;
    case ::common::ExprOpr::kScalarFunc:
      for (const auto& parameter : opr.scalar_func().parameters())
        CollectAstPropertyRefs(parameter, schema, nodeLabels, refs);
      break;
    default:
      break;
    }
  }
}
}  // namespace

namespace fill_detail {


void SetAstContextMetaTag(execution::ContextMeta& meta,
                          const common::PatternIR& pattern,
                          uint32_t tag) {
  if (tag < pattern.nodesInfo.size()) {
    meta.set(static_cast<int32_t>(tag), DataType::VERTEX);
  } else if (tag - pattern.nodesInfo.size() < pattern.relsInfo.size()) {
    meta.set(static_cast<int32_t>(tag), DataType::EDGE);
  }
}
}  // namespace fill_detail

namespace {


bool AddAstContextColumn(execution::Context& ctx,
                         const common::PatternIR& pattern,
                         const PatternMaterializedIndex::Derivation& deriv,
                         uint32_t tag) {
  if (tag < pattern.nodesInfo.size()) {
    if (tag >= deriv.nodeVids.size() || tag >= deriv.nodeLabels.size() ||
        deriv.nodeVids[tag] == kInvalidVid) {
      return false;
    }
    auto builder =
        std::make_unique<execution::MSVertexColumnBuilder>(deriv.nodeLabels[tag]);
    builder->push_back_opt(deriv.nodeVids[tag]);
    ctx.set(static_cast<int>(tag), builder->finish());
    return true;
  }

  const uint32_t relPos = tag - static_cast<uint32_t>(pattern.nodesInfo.size());
  if (relPos >= deriv.relationIdentities.size()) {
    return false;
  }
  const auto& edge = deriv.relationIdentities[relPos];
  if (!edge.valid()) {
    return false;
  }
  execution::SDSLEdgeColumnBuilder builder(
      execution::Direction::kOut,
      execution::LabelTriplet{edge.srcLabel, edge.dstLabel, edge.edgeLabel});
  builder.push_back_opt(edge.src, edge.dst, edge.propertyData, edge.oeOffset,
                        edge.ieOffset);
  ctx.set(static_cast<int>(tag), builder.finish());
  return true;
}

::common::Value PropertyToExpressionValue(const Property& property) {
  ::common::Value value;
  switch (property.type()) {
  case DataTypeId::kEmpty:
    value.set_allocated_none(new ::common::None());
    break;
  case DataTypeId::kBoolean:
    value.set_boolean(property.as_bool());
    break;
  case DataTypeId::kInt32:
    value.set_i32(property.as_int32());
    break;
  case DataTypeId::kUInt32:
    value.set_u32(property.as_uint32());
    break;
  case DataTypeId::kInt64:
    value.set_i64(property.as_int64());
    break;
  case DataTypeId::kUInt64:
    value.set_u64(property.as_uint64());
    break;
  case DataTypeId::kFloat:
    value.set_f32(property.as_float());
    break;
  case DataTypeId::kDouble:
    value.set_f64(property.as_double());
    break;
  case DataTypeId::kDate:
    value.mutable_date()->set_item(property.as_date().to_num_days());
    break;
  case DataTypeId::kTimestampMs:
    value.mutable_timestamp()->set_item(property.as_datetime().milli_second);
    break;
  case DataTypeId::kVarchar:
    value.set_str(std::string(property.as_string_view()));
    break;
  default:
    THROW_RUNTIME_ERROR(
        "PatternMaterializedIndex: unsupported WHERE property override type");
  }
  return value;
}
}  // namespace

namespace fill_detail {


void OverrideAstProperty(::common::Expression& expr,
                         const std::vector<uint32_t>& tags,
                         const std::string& propertyName,
                         const Property& value) {
  for (auto& opr : *expr.mutable_operators()) {
    switch (opr.item_case()) {
    case ::common::ExprOpr::kVar: {
      const auto& var = opr.var();
      if (!var.has_property() || !var.property().has_key() ||
          var.property().key().name() != propertyName ||
          std::find(tags.begin(), tags.end(),
                    static_cast<uint32_t>(var.tag().id())) == tags.end()) {
        break;
      }
      opr.mutable_const_()->CopyFrom(PropertyToExpressionValue(value));
      break;
    }
    case ::common::ExprOpr::kCase: {
      auto* caseOp = opr.mutable_case_();
      for (auto& whenThen : *caseOp->mutable_when_then_expressions()) {
        OverrideAstProperty(*whenThen.mutable_when_expression(), tags,
                            propertyName, value);
        OverrideAstProperty(*whenThen.mutable_then_result_expression(), tags,
                            propertyName, value);
      }
      OverrideAstProperty(*caseOp->mutable_else_result_expression(), tags,
                          propertyName, value);
      break;
    }
    case ::common::ExprOpr::kToTuple:
      for (auto& field : *opr.mutable_to_tuple()->mutable_fields())
        OverrideAstProperty(field, tags, propertyName, value);
      break;
    case ::common::ExprOpr::kScalarFunc:
      for (auto& parameter : *opr.mutable_scalar_func()->mutable_parameters())
        OverrideAstProperty(parameter, tags, propertyName, value);
      break;
    default:
      break;
    }
  }
}

// Evaluate one column's AST for a single derivation: materialize a one-row
// Context (one vertex column per referenced tag, carrying the derivation's
// (label, vid) binding), eval_record, and convert to a storage Property.
// Returns an empty Property when the derivation cannot be bound to the row
// layout (should not happen for complete derivations).
Property EvalAstContribution(
    const common::PatternIR& pattern,
    const PatternMaterializedIndex::AggregateColumnInfo& col,
    const PatternMaterializedIndex::Derivation& deriv,
    const execution::BindedExprBase& bound) {
  execution::Context ctx;
  for (uint32_t tag : col.astTags) {
    if (!AddAstContextColumn(ctx, pattern, deriv, tag))
      return Property();
  }
  const auto& recordBound = bound.Cast<execution::RecordExprBase>();
  auto value = recordBound.eval_record(ctx, 0);
  if (col.funcType == AggregateFuncType::kCount)
    return Property::from_int64(value.IsNull() ? 0 : 1);
  if ((col.funcType == AggregateFuncType::kMin ||
       col.funcType == AggregateFuncType::kMax) && value.IsNull())
    return Property();
  return execution::value_to_property(value);
}
}  // namespace fill_detail

namespace {


bool EvalAstPredicate(const common::PatternIR& pattern,
                      const std::vector<uint32_t>& tags,
                      const PatternMaterializedIndex::Derivation& deriv,
                      const execution::BindedExprBase& bound) {
  execution::Context ctx;
  for (uint32_t tag : tags) {
    if (!AddAstContextColumn(ctx, pattern, deriv, tag))
      return false;
  }
  const auto& recordBound = bound.Cast<execution::RecordExprBase>();
  const auto value = recordBound.eval_record(ctx, 0);
  return !value.IsNull() && value.type().id() == DataTypeId::kBoolean &&
         value.GetValue<bool>();
}
}  // namespace


// ---------------------------------------------------------------------------
// buildAstRuntime — parse stored ASTs into record-mode evaluators
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::buildAstRuntime(const Schema& schema) {
  bool hasAnyAst = predicate_expr_ != nullptr;
  for (const auto& col : aggregate_columns_) {
    if (col.astExpr != nullptr || col.finalizerExpr != nullptr) {
      hasAnyAst = true;
      break;
    }
  }
  if (!hasAnyAst) {
    return;  // Legacy catalog: ast_runtime_ stays null.
  }

  ast_runtime_ = std::make_unique<AstRuntime>();
  ast_runtime_->trees.resize(aggregate_columns_.size());
  ast_runtime_->finalizer_trees.resize(aggregate_columns_.size());

  if (predicate_expr_ != nullptr) {
    CollectAstTags(*predicate_expr_, predicate_ast_tags_);
    CollectAstPropertyRefs(*predicate_expr_, schema, node_all_labels_,
                           predicate_prop_refs_);
    execution::ContextMeta predicateMeta;
    for (uint32_t tag : predicate_ast_tags_) {
      SetAstContextMetaTag(predicateMeta, pattern_ir_, tag);
    }
    try {
      ast_runtime_->predicate_tree = execution::parse_expression(
          *predicate_expr_, predicateMeta, execution::VarType::kRecord);
    } catch (const std::exception& e) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: failed to parse stored WHERE predicate: " +
          std::string(e.what()));
    }
    if (ast_runtime_->predicate_tree == nullptr ||
        ast_runtime_->predicate_tree->type().id() != DataTypeId::kBoolean) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: stored WHERE predicate is not boolean");
    }
  }

  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    auto& col = aggregate_columns_[ci];
    if (col.isFinalizer) {
      // The persisted sentinel identifies aggregate state, not a dense Context
      // slot. Keep catalog ASTs unchanged and bind a compact runtime copy.
      ::common::Expression runtimeExpression = *col.finalizerExpr;
      RemapFinalizerStateTag(runtimeExpression);
      execution::ContextMeta meta;
      meta.set(kFinalizerRuntimeStateTag, DataType(col.finalizerStateType));
      try {
        ast_runtime_->finalizer_trees[ci] = execution::parse_expression(
            runtimeExpression, meta, execution::VarType::kRecord);
      } catch (const std::exception& e) {
        THROW_RUNTIME_ERROR(
            "PatternMaterializedIndex: failed to parse finalized aggregate "
            "expression: " +
            std::string(e.what()));
      }
      continue;
    }
    if (col.isFinalizer || col.astExpr == nullptr) {
      continue;  // COUNT(*) is constant; legacy columns use string metadata.
    }

    // Collect referenced variable tags (pattern-node positions) from the
    // serialized token stream, recursing into nested CASE/Tuple/ScalarFunc
    // payloads (a flat scan would miss the IC14-style nested CASE variables
    // and leave the ContextMeta empty → parse failure → maintainer dropped).
    CollectAstTags(*col.astExpr, col.astTags);

    CollectAstPropertyRefs(*col.astExpr, schema, node_all_labels_, col.astPropRefs);

    // ContextMeta must contain every referenced tag as a vertex column, or
    // parse_record_var throws (out_of_range) at parse time.
    execution::ContextMeta meta;
    for (uint32_t tag : col.astTags) {
      SetAstContextMetaTag(meta, pattern_ir_, tag);
    }

    try {
      ast_runtime_->trees[ci] = execution::parse_expression(
          *col.astExpr, meta, execution::VarType::kRecord);
    } catch (const std::exception& e) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: failed to parse stored aggregate AST: " +
          std::string(e.what()));
    }
    if (ast_runtime_->trees[ci] == nullptr) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: stored aggregate AST parsed to an empty "
          "expression");
    }
    if (col.funcType == AggregateFuncType::kSum &&
        ast_runtime_->trees[ci]->type().id() != col.targetType) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: legacy SUM contribution has a floating "
          "or differently sized numeric type. Rebuild the FILL index using "
          "matching signed-integer contribution and target types before "
          "reading or updating its materialized values.");
    }
  }


}

// ---------------------------------------------------------------------------
// BindAstColumns / ComputeContributionWithAst
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::BindAstColumns(
    PropertyGraph& graph, timestamp_t ts,
    std::vector<std::unique_ptr<execution::BindedExprBase>>& out) const {
  out.clear();
  out.resize(aggregate_columns_.size());
  if (ast_runtime_ == nullptr)
    return;

  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;  // FILL aggregates take no dynamic parameters.
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    const auto& col = aggregate_columns_[ci];
    if (col.isFinalizer || col.astExpr == nullptr) {
      continue;
    }
    out[ci] = ast_runtime_->trees[ci]->bind(&reader, params);
  }
}

void PatternMaterializedIndex::BindFinalizers(
    PropertyGraph& graph, timestamp_t ts,
    std::vector<std::unique_ptr<execution::BindedExprBase>>& out) const {
  out.clear();
  out.resize(aggregate_columns_.size());
  if (ast_runtime_ == nullptr)
    return;
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    if (!aggregate_columns_[ci].isFinalizer ||
        ast_runtime_->finalizer_trees[ci] == nullptr) {
      continue;
    }
    out[ci] = ast_runtime_->finalizer_trees[ci]->bind(&reader, params);
  }
}

Property PatternMaterializedIndex::EvalFinalizer(
    const AggregateColumnInfo& col, const Property& state,
    const execution::BindedExprBase& bound) const {
  execution::Context ctx;
  const int stateTag = kFinalizerRuntimeStateTag;
  switch (col.finalizerStateType) {
  case DataTypeId::kInt64: {
    execution::ValueColumnBuilder<int64_t> builder;
    builder.push_back_opt(state.as_int64());
    ctx.set(stateTag, builder.finish());
    break;
  }
  case DataTypeId::kInt32: {
    execution::ValueColumnBuilder<int32_t> builder;
    builder.push_back_opt(state.as_int32());
    ctx.set(stateTag, builder.finish());
    break;
  }
  case DataTypeId::kFloat: {
    execution::ValueColumnBuilder<float> builder;
    builder.push_back_opt(state.as_float());
    ctx.set(stateTag, builder.finish());
    break;
  }
  case DataTypeId::kDouble: {
    execution::ValueColumnBuilder<double> builder;
    builder.push_back_opt(state.as_double());
    ctx.set(stateTag, builder.finish());
    break;
  }
  default:
    THROW_RUNTIME_ERROR(
        "PatternMaterializedIndex: finalized aggregate state must be numeric");
  }
  return execution::value_to_property(
      bound.Cast<execution::RecordExprBase>().eval_record(ctx, 0));
}

std::unique_ptr<execution::BindedExprBase>
PatternMaterializedIndex::BindPredicate(PropertyGraph& graph,
                                        timestamp_t ts) const {
  if (ast_runtime_ == nullptr || ast_runtime_->predicate_tree == nullptr) {
    return nullptr;
  }
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;
  return ast_runtime_->predicate_tree->bind(&reader, params);
}

void PatternMaterializedIndex::FilterDerivationsByPredicate(
    PropertyGraph& graph, timestamp_t ts,
    std::vector<Derivation>& derivations) const {
  if ((predicate_expr_ == nullptr && exists_predicates_.empty()) || derivations.empty())
    return;
  auto predicate = BindPredicate(graph, ts);
  if (predicate_expr_ != nullptr && predicate == nullptr) {
    THROW_RUNTIME_ERROR(
        "PatternMaterializedIndex: WHERE predicate evaluator is unavailable");
  }
  derivations.erase(std::remove_if(derivations.begin(), derivations.end(),
                                   [&](const Derivation& deriv) {
                                     return !EvaluateExistsPredicates(graph, ts, deriv) ||
                                            (predicate != nullptr && !EvalAstPredicate(
                                         pattern_ir_, predicate_ast_tags_, deriv,
                                         *predicate));
                                   }),
                    derivations.end());
}

bool PatternMaterializedIndex::EvaluateExistsPredicates(
    PropertyGraph& graph, timestamp_t ts, const Derivation& deriv,
    const EdgeOwnershipMap* excluded) const {
  for (const auto& predicate : exists_predicates_) {
    const auto srcLabel = deriv.nodeLabels[predicate.srcNodePos];
    const auto dstLabel = deriv.nodeLabels[predicate.dstNodePos];
    const auto src = deriv.nodeVids[predicate.srcNodePos];
    const auto dst = deriv.nodeVids[predicate.dstNodePos];
    bool exists = false;
    const bool labelsMatch =
        std::find(predicate.srcLabels.begin(), predicate.srcLabels.end(), srcLabel) !=
            predicate.srcLabels.end() &&
        std::find(predicate.dstLabels.begin(), predicate.dstLabels.end(), dstLabel) !=
            predicate.dstLabels.end();
    if (labelsMatch && src != kInvalidVid && dst != kInvalidVid) {
      for (const auto& table : predicate.tables) {
        auto hasWitness = [&](vid_t storedSrc, vid_t storedDst) {
          auto adjacency = graph.GetGenericOutgoingGraphView(
              table.src_label, table.dst_label, table.edge_label, ts)
                               .get_edges(storedSrc);
          for (auto it = adjacency.begin(); it != adjacency.end(); ++it) {
            if (it.get_vertex() != storedDst)
              continue;
            const PhysicalEdgeIdentity identity{
                table.edge_label, table.src_label, table.dst_label,
                storedSrc, storedDst, it.get_offset(), -1, it.get_data_ptr()};
            if (excluded == nullptr || excluded->find(identity) == excluded->end())
              return true;
          }
          return false;
        };
        if (table.src_label == srcLabel && table.dst_label == dstLabel)
          exists = hasWitness(src, dst);
        if (!exists && !predicate.directed && table.src_label == dstLabel &&
            table.dst_label == srcLabel)
          exists = hasWitness(dst, src);
        if (exists)
          break;
      }
    }
    if (exists == predicate.negated)
      return false;
  }
  return true;
}

void PatternMaterializedIndex::ApplyExistentialAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn, Allocator* alloc) {
  if (changes.empty())
    return;

  EdgeOwnershipMap excluded;
  excluded.reserve(changes.size());
  for (const auto& change : changes) {
    auto identity = change.identity;
    if (identity.oeOffset < 0) {
      // The public endpoint-only API is unambiguous only for a sole physical
      // edge. Production mutation paths carry offsets, including parallel
      // edges; never exclude every parallel witness on an endpoint match.
      auto adjacency = graph.GetGenericOutgoingGraphView(
          identity.srcLabel, identity.dstLabel, identity.edgeLabel, ts)
                           .get_edges(identity.src);
      std::optional<PhysicalEdgeIdentity> resolved;
      size_t matches = 0;
      const void* payload = change.propertyData != nullptr
                                ? change.propertyData : identity.propertyData;
      for (auto it = adjacency.begin(); it != adjacency.end(); ++it) {
        if (it.get_vertex() != identity.dst)
          continue;
        ++matches;
        resolved = PhysicalEdgeIdentity{
            identity.edgeLabel, identity.srcLabel, identity.dstLabel,
            identity.src, identity.dst, it.get_offset(), identity.ieOffset,
            it.get_data_ptr()};
        if (payload != nullptr && payload == it.get_data_ptr()) {
          matches = 1;
          break;
        }
      }
      if (matches != 1 || !resolved) {
        THROW_RUNTIME_ERROR(
            "FILL existential maintenance requires an exact physical event identity");
      }
      identity = *resolved;
    }
    excluded.emplace(identity, change.eventId);
  }

  // Every changed outer match contains an event endpoint. Every changed
  // existential truth value binds both witness endpoints to outer vertices.
  // Completing the union of these local anchors therefore covers both kinds
  // of changes, including when one relationship type plays both roles.
  using Seed = std::tuple<uint32_t, label_t, vid_t>;
  std::set<Seed> seeds;
  for (const auto& [edge, eventId] : excluded) {
    (void) eventId;
    for (uint32_t pos = 0; pos < node_all_labels_.size(); ++pos) {
      const auto& labels = node_all_labels_[pos];
      if (std::find(labels.begin(), labels.end(), edge.srcLabel) != labels.end())
        seeds.emplace(pos, edge.srcLabel, edge.src);
      if (std::find(labels.begin(), labels.end(), edge.dstLabel) != labels.end())
        seeds.emplace(pos, edge.dstLabel, edge.dst);
    }
  }
  std::vector<Derivation> candidates;
  for (const auto& [pos, label, vertex] : seeds) {
    auto matches = CompleteAnchoredMatchFromNode(
        graph, ts, pos, vertex, label, /*applyPredicate=*/false);
    candidates.insert(candidates.end(), std::make_move_iterator(matches.begin()),
                      std::make_move_iterator(matches.end()));
  }
  deduplicateDerivations(candidates);
  if (candidates.empty())
    return;

  auto scalarPredicate = BindPredicate(graph, ts);
  if (predicate_expr_ != nullptr && scalarPredicate == nullptr) {
    THROW_RUNTIME_ERROR("FILL WHERE predicate evaluator is unavailable");
  }
  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);
  std::unordered_map<vid_t, AggregatedTargetRow> nodeDeltas;
  RelDeltaMap relDeltas;
  for (const auto& deriv : candidates) {
    if (scalarPredicate != nullptr &&
        !EvalAstPredicate(pattern_ir_, predicate_ast_tags_, deriv, *scalarPredicate))
      continue;
    const bool containsChangedOuterEdge = std::any_of(
        deriv.relationIdentities.begin(), deriv.relationIdentities.end(),
        [&](const auto& edge) { return excluded.find(edge) != excluded.end(); });
    const bool currentPass = EvaluateExistsPredicates(graph, ts, deriv);
    const bool oppositePass = !containsChangedOuterEdge &&
                             EvaluateExistsPredicates(graph, ts, deriv, &excluded);
    const int64_t deltaSign = sign * (static_cast<int64_t>(currentPass) -
                                      static_cast<int64_t>(oppositePass));
    if (deltaSign == 0)
      continue;
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.isFinalizer)
        continue;
      auto contribution = ComputeContributionWithAst(
          graph, ts, col, deriv, &boundAsts, ci);
      if (contribution.type() == DataTypeId::kEmpty)
        continue;
      auto delta = TypedAdd(Property(), contribution, deltaSign, col.targetType,
                             col.wrapsSignedArithmetic);
      if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
        if (col.targetPropId < 0)
          continue;
        const auto anchor = deriv.nodeVids[anchor_pos_];
        auto& row = nodeDeltas[anchor];
        row.anchorSrc = anchor;
        row.anchorSrcLabel = deriv.nodeLabels[anchor_pos_];
        row.columnContribs.resize(aggregate_columns_.size());
        row.columnContribs[ci] = TypedAdd(row.columnContribs[ci], delta, +1,
                                          col.targetType, col.wrapsSignedArithmetic);
      } else if (!col.targetPropName.empty()) {
        const uint64_t key =
            (static_cast<uint64_t>(deriv.nodeVids[anchor_src_pos_]) << 32) |
            deriv.nodeVids[anchor_dst_pos_];
        relDeltas[key].emplace_back(col.targetPropName, delta, col.targetType);
      }
    }
  }
  if (!nodeDeltas.empty()) {
    std::vector<AggregatedTargetRow> rows;
    rows.reserve(nodeDeltas.size());
    for (auto& [key, row] : nodeDeltas) {
      (void) key;
      rows.push_back(std::move(row));
    }
    FlushAggregatedNodeWriteback(graph, ts, rows, +1, txn);
  }
  if (!relDeltas.empty())
    ApplyMergedRelAggregateDeltas(graph, ts, relDeltas, +1, txn,
                                  txn ? &txn->getAllocator() : alloc);
}

bool PatternMaterializedIndex::EvaluatePredicateWithPropertyOverride(
    PropertyGraph& graph, timestamp_t ts, const Derivation& deriv,
    const std::vector<uint32_t>& overriddenTags,
    const std::string& propertyName, const Property& value) const {
  if (!EvaluateExistsPredicates(graph, ts, deriv))
    return false;
  if (predicate_expr_ == nullptr)
    return true;
  ::common::Expression overridden = *predicate_expr_;
  OverrideAstProperty(overridden, overriddenTags, propertyName, value);
  execution::ContextMeta meta;
  for (uint32_t tag : predicate_ast_tags_)
    SetAstContextMetaTag(meta, pattern_ir_, tag);
  auto tree = execution::parse_expression(overridden, meta,
                                          execution::VarType::kRecord);
  if (tree == nullptr)
    return false;
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;
  auto bound = tree->bind(&reader, params);
  return bound != nullptr &&
         EvalAstPredicate(pattern_ir_, predicate_ast_tags_, deriv, *bound);
}

Property PatternMaterializedIndex::ComputeContributionWithAst(
    PropertyGraph& graph, timestamp_t ts, const AggregateColumnInfo& col,
    const Derivation& deriv,
    const std::vector<std::unique_ptr<execution::BindedExprBase>>* bound,
    size_t colIdx) {
  if (bound != nullptr && colIdx < bound->size() &&
      (*bound)[colIdx] != nullptr) {
    // AST column: evaluate the stored expression over this derivation's
    // binding. On empty result the caller skips the contribution — never
    // fall back to the string-parsed path for an AST column (the legacy
    // labelCheck* fields are unset and would contribute garbage).
    return EvalAstContribution(pattern_ir_, col, deriv, *(*bound)[colIdx]);
  }
  // Legacy column (no serialized AST): string-parsed contribution.
  return ComputeContribution(graph, ts, col, deriv);
}

}  // namespace neug
