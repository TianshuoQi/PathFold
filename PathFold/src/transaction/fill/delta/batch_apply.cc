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


bool MaintainerWatchesPhysicalTable(
    const detail::MaintenanceStrategy& maintainer, label_t edgeLabel,
    label_t srcLabel, label_t dstLabel) {
  const EdgeTableSubscription event{edgeLabel, srcLabel, dstLabel};
  const auto& tables = maintainer.watched_edge_tables();
  return std::find(tables.begin(), tables.end(), event) != tables.end();
}

std::shared_ptr<const EdgeOwnershipMap> BuildEdgeOwnershipMap(
    const EdgeChangeBatch& changes) {
  auto result = std::make_shared<EdgeOwnershipMap>();
  result->reserve(changes.size());
  for (const auto& change : changes) {
    auto [it, inserted] = result->emplace(change.identity, change.eventId);
    if (!inserted) {
      it->second = std::min(it->second, change.eventId);
    }
  }
  return result;
}

std::vector<std::pair<vid_t, vid_t>> EdgeChangeEndpoints(
    const EdgeChangeBatch& changes) {
  std::vector<std::pair<vid_t, vid_t>> endpoints;
  endpoints.reserve(changes.size());
  for (const auto& change : changes) {
    endpoints.emplace_back(change.identity.src, change.identity.dst);
  }
  return endpoints;
}

EdgeChangeBatch EndpointOnlyChanges(
    EdgeChangeKind kind, label_t edgeLabel, label_t srcLabel,
    label_t dstLabel, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  EdgeChangeBatch changes;
  changes.reserve(edges.size());
  for (const auto& [src, dst] : edges) {
    EdgeChange change;
    change.kind = kind;
    change.identity = {edgeLabel, srcLabel, dstLabel, src, dst, -1, -1};
    change.eventId = changes.size();
    changes.push_back(std::move(change));
  }
  return changes;
}

// Batch-combined AST evaluation (the GeneralExpr pattern): push all
// derivations as rows into ONE multi-row Context and evaluate each row via
// eval_record(ctx, i). Avoids per-derivation column construction/allocation
// in the hot batch path — the column builders are built once per tag and
// MSVertexColumnBuilder::push_back_vertex handles label switches between
// rows internally. All derivations must be complete (every referenced tag
// bound to a valid (label, vid) pair), which CompleteAnchoredMatch
// guarantees for returned derivations.
std::vector<Property> EvalAstContributionsBatch(
    const common::PatternIR& pattern,
    const PatternMaterializedIndex::AggregateColumnInfo& col,
    const std::vector<PatternMaterializedIndex::Derivation>& derivs,
    const execution::BindedExprBase& bound) {
  std::vector<Property> result(derivs.size());
  if (derivs.empty())
    return result;
  execution::Context ctx;
  for (uint32_t tag : col.astTags) {
    if (tag >= pattern.nodesInfo.size()) {
      for (size_t i = 0; i < derivs.size(); ++i)
        result[i] = EvalAstContribution(pattern, col, derivs[i], bound);
      return result;
    }
    auto builder = std::make_unique<execution::MSVertexColumnBuilder>(
        derivs[0].nodeLabels[tag]);
    builder->reserve(derivs.size());
    for (const auto& deriv : derivs) {
      builder->push_back_vertex(
          execution::VertexRecord{deriv.nodeLabels[tag], deriv.nodeVids[tag]});
    }
    ctx.set(static_cast<int>(tag), builder->finish());
  }
  const auto& recordBound = bound.Cast<execution::RecordExprBase>();
  for (size_t i = 0; i < derivs.size(); ++i) {
    auto value = recordBound.eval_record(ctx, i);
    result[i] = col.funcType == AggregateFuncType::kCount
                    ? Property::from_int64(value.IsNull() ? 0 : 1)
                    : execution::value_to_property(value);
  }
  return result;
}
}  // namespace


// ---------------------------------------------------------------------------
// Vertex property change propagation (issues.md #8)
// ---------------------------------------------------------------------------

std::vector<std::pair<label_t, int>>
PatternMaterializedIndex::watched_vertex_properties() const {
  if (source_runtime_) return source_runtime_->vertexProperties;
  std::vector<std::pair<label_t, int>> result;
  for (const auto& [nodePos, label, propId] : predicate_prop_refs_) {
    if (nodePos >= node_labels_.size())
      continue;
    const auto subscription =
        std::pair<label_t, int>{label, propId};
    if (std::find(result.begin(), result.end(), subscription) == result.end())
      result.push_back(subscription);
  }
  for (const auto& col : aggregate_columns_) {
    for (const auto& [nodePos, label, propId] : col.astPropRefs) {
      if (nodePos >= node_labels_.size())
        continue;
      const auto subscription = std::pair<label_t, int>{label, propId};
      if (std::find(result.begin(), result.end(), subscription) == result.end())
        result.push_back(subscription);
    }
  }
  for (const auto& strategy : strategy_delegates_) {
    for (const auto& subscription : strategy->watched_vertex_properties()) {
      if (std::find(result.begin(), result.end(), subscription) ==
          result.end()) {
        result.push_back(subscription);
      }
    }
  }
  return result;
}

bool PatternMaterializedIndex::watches_edge_property(
    label_t edge_label, label_t src_label, label_t dst_label,
    const std::string& name) const {
  if (source_runtime_) {
    if (edge_label == source_runtime_->target && !source_runtime_->node &&
        std::find(source_runtime_->columns.begin(),
                  source_runtime_->columns.end(),
                  name) != source_runtime_->columns.end())
      return false;
    return watched_edge_labels_.contains(edge_label) &&
           source_runtime_->references(name);
  }

  std::vector<uint32_t> tags;
  for (size_t pos = 0; pos < path_edges_.size(); ++pos) {
    const auto& edge = path_edges_[pos];
    if (std::find(edge.edge_labels.begin(), edge.edge_labels.end(), edge_label) !=
            edge.edge_labels.end() &&
        std::find(edge.physical_label_pairs.begin(), edge.physical_label_pairs.end(),
                  std::pair{src_label, dst_label}) != edge.physical_label_pairs.end())
      tags.push_back(static_cast<uint32_t>(pattern_ir_.nodesInfo.size() + pos));
  }
  if (tags.empty())
    return false;
  std::function<bool(const ::common::Expression&)> references =
      [&](const ::common::Expression& expression) {
    for (const auto& op : expression.operators()) {
      switch (op.item_case()) {
      case ::common::ExprOpr::kVar:
        if (op.var().has_property() && op.var().property().has_key() &&
            op.var().property().key().name() == name &&
            std::find(tags.begin(), tags.end(),
                      static_cast<uint32_t>(op.var().tag().id())) != tags.end())
          return true;
        break;
      case ::common::ExprOpr::kCase:
        for (const auto& branch : op.case_().when_then_expressions())
          if (references(branch.when_expression()) || references(branch.then_result_expression()))
            return true;
        if (references(op.case_().else_result_expression()))
          return true;
        break;
      case ::common::ExprOpr::kToTuple:
        for (const auto& field : op.to_tuple().fields())
          if (references(field)) return true;
        break;
      case ::common::ExprOpr::kScalarFunc:
        for (const auto& argument : op.scalar_func().parameters())
          if (references(argument)) return true;
        break;
      default:
        break;
      }
    }
    return false;
  };
  if (predicate_expr_ && references(*predicate_expr_))
    return true;
  for (const auto& col : aggregate_columns_)
    if (col.astExpr && references(*col.astExpr))
      return true;
  return false;
}

bool PatternMaterializedIndex::depends_on_relation_output(
    const PatternMaterializedIndex& producer) const {
  if (!producer.produced_edge_label_)
    return false;
  const auto& pairs = producer.source_runtime_
                          ? producer.source_runtime_->pairs
                          : producer.anchor_label_pairs_;
  for (const auto& table : watched_edge_tables_) {
    if (table.edge_label != *producer.produced_edge_label_)
      continue;
    if (!pairs.empty() &&
        std::find(pairs.begin(), pairs.end(),
                  std::pair{table.src_label, table.dst_label}) ==
            pairs.end())
      continue;
    // Derived relations (including the specialized recursive strategy) create
    // and remove witnesses. Every reader of their membership is a consumer.
    if (producer.source_runtime_ ? producer.source_runtime_->derived
                                 : producer.anchor_edge_pos_ == UINT32_MAX)
      return true;
    // Existing-edge FILLs preserve the carrier. Only a read of a written
    // column creates a dependency, including predicates and finalizers. Keep
    // produced_edge_label_ intact: vertex deletion still has to delete source
    // tables before the carrier on which these columns are maintained.
    if (producer.source_runtime_) {
      for (const auto& column : producer.source_runtime_->columns)
        if (watches_edge_property(table.edge_label, table.src_label,
                                  table.dst_label, column))
          return true;
      continue;
    }
    for (const auto& column : producer.aggregate_columns_) {
      if (!column.targetPropName.empty() &&
          watches_edge_property(table.edge_label, table.src_label,
                                table.dst_label, column.targetPropName))
        return true;
    }
  }
  return false;
}

void PatternMaterializedIndex::ApplyPropertyChange(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<Derivation>& candidates,
    const std::function<std::vector<uint32_t>(const Derivation&)>& tags,
    const std::string& propertyName, const Property& oldValue,
    const Property& newValue, UpdateTransaction* txn, Allocator* alloc) {
  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);
  std::unordered_map<vid_t, AggregatedTargetRow> nodeDeltas;
  RelDeltaMap relDeltas;
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;
  for (const auto& deriv : candidates) {
    const auto overriddenTags = tags(deriv);
    if (overriddenTags.empty())
      continue;
    const bool oldPass = EvaluatePredicateWithPropertyOverride(
        graph, ts, deriv, overriddenTags, propertyName, oldValue);
    const bool newPass = EvaluatePredicateWithPropertyOverride(
        graph, ts, deriv, overriddenTags, propertyName, newValue);
    if (!oldPass && !newPass)
      continue;
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.isFinalizer)
        continue;
      auto contribution = [&](const Property& value) {
        if (col.astExpr == nullptr)
          return ComputeContributionWithAst(graph, ts, col, deriv, &boundAsts, ci);
        ::common::Expression overridden = *col.astExpr;
        OverrideAstProperty(overridden, overriddenTags, propertyName, value);
        execution::ContextMeta meta;
        for (uint32_t tag : col.astTags)
          SetAstContextMetaTag(meta, pattern_ir_, tag);
        auto tree = execution::parse_expression(
            overridden, meta, execution::VarType::kRecord);
        if (tree == nullptr)
          THROW_RUNTIME_ERROR("FILL property change has no expression evaluator");
        auto bound = tree->bind(&reader, params);
        return EvalAstContribution(pattern_ir_, col, deriv, *bound);
      };
      Property delta;
      if (oldPass) {
        auto oldContribution = contribution(oldValue);
        if (oldContribution.type() != DataTypeId::kEmpty)
          delta = TypedAdd(delta, oldContribution, -1, col.targetType,
                           col.wrapsSignedArithmetic);
      }
      if (newPass) {
        auto newContribution = contribution(newValue);
        if (newContribution.type() != DataTypeId::kEmpty)
          delta = TypedAdd(delta, newContribution, +1, col.targetType,
                           col.wrapsSignedArithmetic);
      }
      if (delta.type() == DataTypeId::kEmpty || IsNumericZero(delta))
        continue;
      if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
        if (col.targetPropId < 0)
          continue;
        const vid_t anchor = deriv.nodeVids[anchor_pos_];
        auto& row = nodeDeltas[anchor];
        row.anchorSrc = anchor;
        row.anchorSrcLabel = deriv.nodeLabels[anchor_pos_];
        row.columnContribs.resize(aggregate_columns_.size());
        row.columnContribs[ci] =
            TypedAdd(row.columnContribs[ci], delta, +1, col.targetType,
                     col.wrapsSignedArithmetic);
      } else if (!col.targetPropName.empty()) {
        const uint64_t key =
            (static_cast<uint64_t>(deriv.nodeVids[anchor_src_pos_]) << 32) |
            deriv.nodeVids[anchor_dst_pos_];
        relDeltas[key].emplace_back(col.targetPropName, delta, col.targetType);
      }
    }
  }
  // Combine old/new before publication: a surviving group must not disappear
  // temporarily between retracting its old expression and adding its new one.
  if (!nodeDeltas.empty()) {
    std::vector<AggregatedTargetRow> rows;
    rows.reserve(nodeDeltas.size());
    for (auto& [key, row] : nodeDeltas)
      rows.push_back(std::move(row));
    FlushAggregatedNodeWriteback(graph, ts, rows, +1, txn);
  }
  if (!relDeltas.empty())
    ApplyMergedRelAggregateDeltas(graph, ts, relDeltas, +1, txn,
                                 txn ? &txn->getAllocator() : alloc);
}

bool PatternMaterializedIndex::TryMarkGeneralExtremumPropertyChange(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<Derivation>& candidates,
    const std::function<std::vector<uint32_t>(const Derivation&)>& tags,
    const std::string& propertyName, const Property& oldValue,
    const Property& newValue) {
  auto& runtime = *source_runtime_;
  if ((!runtime.generalNodeExtremum && !runtime.generalRelExtremum) ||
      !runtime.initialized || runtime.full ||
      std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH"))
    return false;
  const auto keyedLabel = runtime.generalNodeExtremum
      ? runtime.target : runtime.generalRelExtremum->source;
  if (!std::all_of(runtime.affected.begin(), runtime.affected.end(),
                   [&](const auto& entry) {
                     return entry.first == keyedLabel || entry.second.empty();
                   }))
    return false;
  auto& matcher = runtime.generalNodeExtremum
      ? *runtime.generalNodeExtremum->matcher
      : *runtime.generalRelExtremum->matcher;
  const auto ci = runtime.generalNodeExtremum
      ? runtime.generalNodeExtremum->aggregateColumn
      : runtime.generalRelExtremum->aggregateColumn;
  std::vector<SourceRuntime::GeneralExtremumColumn> columns;
  if (runtime.generalNodeExtremum) {
    const auto& plan = *runtime.generalNodeExtremum;
    columns.push_back({ci, plan.minimum, plan.valueType, plan.targetProperty});
    columns.insert(columns.end(), plan.extraColumns.begin(), plan.extraColumns.end());
  } else {
    const auto& plan = *runtime.generalRelExtremum;
    columns.push_back({ci, plan.minimum, plan.valueType, plan.targetProperty});
    columns.insert(columns.end(), plan.extraColumns.begin(), plan.extraColumns.end());
  }
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap params;
  auto argument = [&](const SourceRuntime::GeneralExtremumColumn& spec,
                      const Derivation& derivation,
                      const std::vector<uint32_t>& changedTags,
                      const Property& value) {
    const auto& column = matcher.aggregate_columns_[spec.aggregateColumn];
    ::common::Expression expression = *column.astExpr;
    OverrideAstProperty(expression, changedTags, propertyName, value);
    execution::ContextMeta meta;
    for (auto tag : column.astTags)
      SetAstContextMetaTag(meta, matcher.pattern_ir_, tag);
    auto tree = execution::parse_expression(
        expression, meta, execution::VarType::kRecord);
    if (!tree) THROW_RUNTIME_ERROR("MIN/MAX property argument cannot be evaluated");
    auto bound = tree->bind(&reader, params);
    return EvalAstContribution(matcher.pattern_ir_, column, derivation, *bound);
  };
  for (const auto& derivation : candidates) {
    const auto changedTags = tags(derivation);
    if (changedTags.empty())
      continue;
    const bool oldPass = matcher.EvaluatePredicateWithPropertyOverride(
        graph, ts, derivation, changedTags, propertyName, oldValue);
    const bool newPass = matcher.EvaluatePredicateWithPropertyOverride(
        graph, ts, derivation, changedTags, propertyName, newValue);
    if (!oldPass && !newPass)
      continue;
    for (const auto& spec : columns) {
      const auto oldCandidate =
          oldPass ? argument(spec, derivation, changedTags, oldValue)
                  : Property();
      const auto newCandidate =
          newPass ? argument(spec, derivation, changedTags, newValue)
                  : Property();
      Property current, rows;
      DataTypeId valueType;
      bool minimum;
      bool foundPending = false;
      vid_t dirtyKey;
      uint64_t packedKey = 0;
      if (runtime.generalNodeExtremum) {
        auto& plan = *runtime.generalNodeExtremum;
        const auto key = derivation.nodeVids[matcher.anchor_pos_];
        if (key == kInvalidVid ||
            runtime.affected[runtime.target].contains(key))
          continue;
        dirtyKey = key;
        valueType = spec.valueType;
        minimum = spec.minimum;
        if (spec.aggregateColumn == plan.aggregateColumn) {
          const auto found = plan.pending.find(key);
          foundPending = found != plan.pending.end();
          if (foundPending)
            current = found->second;
        } else if (const auto pending = plan.extraPending.find(key);
                   pending != plan.extraPending.end()) {
          const auto found = pending->second.find(spec.aggregateColumn);
          foundPending = found != pending->second.end();
          if (foundPending)
            current = found->second;
        }
        if (!foundPending)
          current =
              graph
                  .GetVertexPropertyColumn(runtime.target, spec.targetProperty)
                  ->get_prop(key);
        rows =
            graph
                .GetVertexPropertyColumn(runtime.target, plan.presenceProperty)
                ->get_prop(key);
      } else {
        auto& plan = *runtime.generalRelExtremum;
        const auto source = derivation.nodeVids[matcher.anchor_src_pos_];
        const auto destination = derivation.nodeVids[matcher.anchor_dst_pos_];
        if (source == kInvalidVid || destination == kInvalidVid ||
            runtime.affected[plan.source].contains(source))
          continue;
        dirtyKey = source;
        packedKey = (uint64_t(source) << 32) | destination;
        valueType = spec.valueType;
        minimum = spec.minimum;
        if (spec.aggregateColumn == plan.aggregateColumn) {
          const auto found = plan.pending.find(packedKey);
          foundPending = found != plan.pending.end();
          if (foundPending)
            current = found->second;
        } else if (const auto pending = plan.extraPending.find(packedKey);
                   pending != plan.extraPending.end()) {
          const auto found = pending->second.find(spec.aggregateColumn);
          foundPending = found != pending->second.end();
          if (foundPending)
            current = found->second;
        }
        const auto view = graph.GetGenericOutgoingGraphView(
            plan.source, plan.destination, runtime.target, ts);
        const auto target = graph.GetEdgeDataAccessor(
            plan.source, plan.destination, runtime.target, spec.targetProperty);
        const auto present =
            graph.GetEdgeDataAccessor(plan.source, plan.destination,
                                      runtime.target, plan.presenceProperty);
        size_t matches = 0;
        const auto adjacent = view.get_edges(source);
        for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge)
          if (edge.get_vertex() == destination) {
            if (!foundPending)
              current = target.get_data(edge);
            rows = present.get_data(edge);
            ++matches;
          }
        if (matches != 1) {
          runtime.affected[plan.source].insert(source);
          continue;
        }
      }
      auto markDirty = [&] {
        if (runtime.generalNodeExtremum) {
          runtime.affected[runtime.target].insert(dirtyKey);
          runtime.generalNodeExtremum->pending.erase(dirtyKey);
          runtime.generalNodeExtremum->extraPending.erase(dirtyKey);
        } else {
          runtime.affected[runtime.generalRelExtremum->source].insert(dirtyKey);
          auto& pending = runtime.generalRelExtremum->pending;
          for (auto it = pending.begin(); it != pending.end();)
            if (static_cast<vid_t>(it->first >> 32) == dirtyKey)
              it = pending.erase(it);
            else
              ++it;
          auto& extra = runtime.generalRelExtremum->extraPending;
          for (auto it = extra.begin(); it != extra.end();)
            if (static_cast<vid_t>(it->first >> 32) == dirtyKey)
              it = extra.erase(it);
            else
              ++it;
        }
      };
      auto valid = [&](const Property& candidate) {
        if (candidate.type() != valueType)
          return false;
        if (valueType == DataTypeId::kFloat)
          return !std::isnan(candidate.as_float());
        if (valueType == DataTypeId::kDouble)
          return !std::isnan(candidate.as_double());
        return true;
      };
      if (rows.type() != DataTypeId::kInt64 || !valid(current) ||
          (oldPass && !valid(oldCandidate)) ||
          (newPass && !valid(newCandidate))) {
        markDirty();
        continue;
      }
      const bool improves =
          newPass &&
          ((rows.as_int64() == 0 && !foundPending) ||
           (minimum ? newCandidate < current : current < newCandidate));
      const bool removesExtreme =
          oldPass && oldCandidate == current &&
          (!newPass || (!improves && newCandidate != current));
      if (removesExtreme) {
        markDirty();
      } else if (improves) {
        if (runtime.generalNodeExtremum) {
          auto& plan = *runtime.generalNodeExtremum;
          if (spec.aggregateColumn == plan.aggregateColumn)
            plan.pending[dirtyKey] = newCandidate;
          else
            plan.extraPending[dirtyKey][spec.aggregateColumn] = newCandidate;
        } else {
          auto& plan = *runtime.generalRelExtremum;
          if (spec.aggregateColumn == plan.aggregateColumn)
            plan.pending[packedKey] = newCandidate;
          else
            plan.extraPending[packedKey][spec.aggregateColumn] = newCandidate;
        }
      }
    }
  }
  const bool pending =
      runtime.generalNodeExtremum
          ? !runtime.generalNodeExtremum->pending.empty() ||
                !runtime.generalNodeExtremum->extraPending.empty()
          : !runtime.generalRelExtremum->pending.empty() ||
                !runtime.generalRelExtremum->extraPending.empty();
  runtime.dirty |=
      pending ||
      std::any_of(runtime.affected.begin(), runtime.affected.end(),
                  [](const auto& entry) { return !entry.second.empty(); });
  if (fill_registry_)
    fill_registry_->RecordMaintenancePath(target_name_, "generic_extremum", 0,
                                          candidates.size());
  return true;
}

void PatternMaterializedIndex::OnVertexPropertyChangedImpl(
    PropertyGraph& graph, timestamp_t ts, label_t vertex_label, vid_t vid,
    int prop_id, const Property& old_val, const Property& new_val,
    UpdateTransaction* txn, Allocator* alloc) {
  if (source_runtime_) {
    auto& r = *source_runtime_;
    if ((r.generalNodeExtremum || r.generalRelExtremum) && r.initialized &&
        !r.full && !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
      auto& matcher = r.generalNodeExtremum
          ? *r.generalNodeExtremum->matcher : *r.generalRelExtremum->matcher;
      const auto subscriptions = matcher.watched_vertex_properties();
      if (std::find(subscriptions.begin(), subscriptions.end(),
                    std::pair<label_t, int>{vertex_label, prop_id}) !=
          subscriptions.end()) {
        std::vector<Derivation> candidates;
        for (size_t pos = 0; pos < matcher.node_all_labels_.size(); ++pos) {
          const auto& labels = matcher.node_all_labels_[pos];
          if (std::find(labels.begin(), labels.end(), vertex_label) == labels.end())
            continue;
          auto matches = matcher.CompleteAnchoredMatchFromNode(
              graph, ts, pos, vid, vertex_label, false);
          candidates.insert(candidates.end(),
                            std::make_move_iterator(matches.begin()),
                            std::make_move_iterator(matches.end()));
        }
        matcher.deduplicateDerivations(candidates);
        const auto name = graph.schema().get_vertex_schema(vertex_label)
            ->get_property_name(prop_id);
        if (TryMarkGeneralExtremumPropertyChange(
                graph, ts, candidates,
                [&](const Derivation& derivation) {
                  std::vector<uint32_t> tags;
                  for (uint32_t pos = 0; pos < derivation.nodeVids.size(); ++pos)
                    if (derivation.nodeVids[pos] == vid &&
                        derivation.nodeLabels[pos] == vertex_label)
                      tags.push_back(pos);
                  return tags;
                }, name, old_val, new_val))
          return;
      }
    }
    if (r.directNodeExtremum && r.initialized && !r.full && !r.dirty &&
        vertex_label == r.directNodeExtremum->valueLabel &&
        prop_id == r.directNodeExtremum->valueProperty &&
        !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
      auto& plan = *r.directNodeExtremum;
      const auto stored = graph.GetVertexPropertyColumn(
          r.target, plan.targetProperty);
      const auto presence = graph.GetVertexPropertyColumn(
          r.target, plan.presenceProperty);
      auto& affected = r.affected[r.target];
      auto visit = [&](vid_t key) {
        if (affected.contains(key)) return;
        const auto found = plan.pending.find(key);
        const auto current = found == plan.pending.end()
            ? stored->get_prop(key) : found->second;
        const auto present = presence->get_prop(key);
        const auto zero = get_default_value(plan.valueType);
        const bool unordered = plan.valueType == DataTypeId::kFloat
            ? ((old_val.type() == plan.valueType && std::isnan(old_val.as_float())) ||
               (new_val.type() == plan.valueType && std::isnan(new_val.as_float())) ||
               (current.type() == plan.valueType && std::isnan(current.as_float())))
            : plan.valueType == DataTypeId::kDouble &&
              ((old_val.type() == plan.valueType && std::isnan(old_val.as_double())) ||
               (new_val.type() == plan.valueType && std::isnan(new_val.as_double())) ||
               (current.type() == plan.valueType && std::isnan(current.as_double())));
        if (old_val.type() != plan.valueType ||
            new_val.type() != plan.valueType ||
            current.type() != plan.valueType ||
            present.type() != DataTypeId::kInt64 || unordered ||
            (present.as_int64() != 0 && current == zero &&
             found == plan.pending.end())) {
          affected.insert(key);
          return;
        }
        const bool improves = plan.minimum ? new_val < current : current < new_val;
        if (improves) plan.pending[key] = new_val;
        else if (old_val == current && new_val != current) affected.insert(key);
      };
      if (plan.secondHop) {
        const auto previous = graph.GetGenericIncomingGraphView(
            plan.secondHop->destination, plan.secondHop->source,
            plan.secondHop->edge, ts);
        const auto first = graph.GetGenericIncomingGraphView(
            plan.destination, plan.source, plan.edge, ts);
        for (auto middle : previous.get_edges(vid))
          for (auto key : first.get_edges(middle)) visit(key);
      } else if (plan.anchorIsSource) {
        const auto incoming = graph.GetGenericIncomingGraphView(
            plan.destination, plan.source, plan.edge, ts);
        for (auto key : incoming.get_edges(vid)) visit(key);
      } else {
        const auto outgoing = graph.GetGenericOutgoingGraphView(
            plan.source, plan.destination, plan.edge, ts);
        for (auto key : outgoing.get_edges(vid)) visit(key);
      }
      if (!affected.empty()) {
        for (const auto& [key, unused] : plan.pending) affected.insert(key);
        plan.pending.clear();
      }
      r.dirty = !affected.empty() || !plan.pending.empty();
      return;
    }
    MarkSourceAffected(graph, ts, vertex_label, vid);
    return;
  }
  std::vector<uint32_t> positions;
  auto collect = [&](const auto& refs) {
    for (const auto& [pos, label, property] : refs) {
      if (property == prop_id && label == vertex_label && pos < node_all_labels_.size())
        positions.push_back(pos);
    }
  };
  collect(predicate_prop_refs_);
  for (const auto& col : aggregate_columns_)
    collect(col.astPropRefs);
  std::sort(positions.begin(), positions.end());
  positions.erase(std::unique(positions.begin(), positions.end()), positions.end());
  std::vector<Derivation> candidates;
  for (uint32_t pos : positions) {
    auto matches = CompleteAnchoredMatchFromNode(
        graph, ts, pos, vid, vertex_label, /*applyPredicate=*/false);
    candidates.insert(candidates.end(), std::make_move_iterator(matches.begin()),
                      std::make_move_iterator(matches.end()));
  }
  deduplicateDerivations(candidates);
  if (!candidates.empty()) {
    const auto name = graph.schema().get_vertex_schema(vertex_label)
                          ->get_property_name(prop_id);
    ApplyPropertyChange(graph, ts, candidates,
        [&](const Derivation& deriv) {
          std::vector<uint32_t> tags;
          // Replace every occurrence of the same physical vertex, including
          // aliases whose property reference was not the discovery anchor.
          for (uint32_t pos = 0; pos < deriv.nodeVids.size(); ++pos)
            if (deriv.nodeVids[pos] == vid && deriv.nodeLabels[pos] == vertex_label)
              tags.push_back(pos);
          return tags;
        }, name, old_val, new_val, txn, alloc);
  }
  for (const auto& strategy : strategy_delegates_) {
    const auto watched = strategy->watched_vertex_properties();
    if (std::find(watched.begin(), watched.end(),
                  std::pair<label_t, int>{vertex_label, prop_id}) == watched.end())
      continue;
    if (txn)
      strategy->OnVertexPropertyChanged(*txn, vertex_label, vid, prop_id,
                                        old_val, new_val);
    else
      strategy->OnVertexPropertyChanged(graph, ts, vertex_label, vid, prop_id,
                                        old_val, new_val);
  }
}

void PatternMaterializedIndex::OnVertexPropertyChanged(
    PropertyGraph& graph, timestamp_t ts, label_t vertex_label, vid_t vid,
    int prop_id, const Property& old_val, const Property& new_val, Allocator* alloc) {
  OnVertexPropertyChangedImpl(graph, ts, vertex_label, vid, prop_id,
                              old_val, new_val, nullptr, alloc);
}

void PatternMaterializedIndex::OnVertexPropertyChanged(
    UpdateTransaction& txn, label_t vertex_label, vid_t vid, int prop_id,
    const Property& old_val, const Property& new_val) {
  OnVertexPropertyChangedImpl(txn.graph(), txn.timestamp(), vertex_label, vid,
                              prop_id, old_val, new_val, &txn, &txn.getAllocator());
}

void PatternMaterializedIndex::OnEdgePropertyChangedImpl(
    PropertyGraph& graph, timestamp_t ts, const PhysicalEdgeIdentity& edge,
    int prop_id, const Property& old_val, const Property& new_val,
    UpdateTransaction* txn, Allocator* alloc) {
  const auto name = graph.schema()
                        .get_edge_schema(edge.srcLabel, edge.dstLabel, edge.edgeLabel)
                        ->get_property_name(prop_id);
  if (!watches_edge_property(edge.edgeLabel, edge.srcLabel, edge.dstLabel, name))
    return;
  if (source_runtime_) {
    auto& r = *source_runtime_;
    if ((r.generalNodeExtremum || r.generalRelExtremum) && r.initialized &&
        !r.full && !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
      auto& matcher = r.generalNodeExtremum
          ? *r.generalNodeExtremum->matcher : *r.generalRelExtremum->matcher;
      // Changing an internal edge property can enable or disable paths on
      // either side of the edge. The endpoint argument override below only
      // models a projected binding, so use the keyed source for this case.
      if (!(matcher.ast_runtime_ && matcher.ast_runtime_->recursive_edge_predicate) &&
          matcher.watches_edge_property(
              edge.edgeLabel, edge.srcLabel, edge.dstLabel, name)) {
        std::vector<Derivation> candidates;
        for (size_t pos = 0; pos < matcher.path_edges_.size(); ++pos) {
          const auto& hop = matcher.path_edges_[pos];
          if (std::find(hop.edge_labels.begin(), hop.edge_labels.end(),
                        edge.edgeLabel) == hop.edge_labels.end())
            continue;
          const auto& rel = matcher.pattern_ir_.relsInfo[pos];
          auto collect = [&](vid_t vertex, label_t label) {
            auto matches = matcher.CompleteAnchoredMatchFromNode(
                graph, ts, rel.srcNodeIdx, vertex, label, false);
            for (auto& derivation : matches)
              if (pos < derivation.relationIdentities.size() &&
                  derivation.relationIdentities[pos] == edge)
                candidates.push_back(std::move(derivation));
          };
          collect(hop.is_outgoing ? edge.src : edge.dst,
                  hop.is_outgoing ? edge.srcLabel : edge.dstLabel);
          if (rel.edgeType == common::EdgeType::UNDIRECTED)
            collect(hop.is_outgoing ? edge.dst : edge.src,
                    hop.is_outgoing ? edge.dstLabel : edge.srcLabel);
        }
        matcher.deduplicateDerivations(candidates);
        if (TryMarkGeneralExtremumPropertyChange(
                graph, ts, candidates,
                [&](const Derivation& derivation) {
                  std::vector<uint32_t> tags;
                  for (uint32_t pos = 0; pos < derivation.relationIdentities.size(); ++pos)
                    if (derivation.relationIdentities[pos] == edge)
                      tags.push_back(static_cast<uint32_t>(matcher.pattern_ir_.nodesInfo.size()) + pos);
                  return tags;
                }, name, old_val, new_val))
          return;
      }
    }
    if (r.directNodeExtremum && r.initialized && !r.full && !r.dirty &&
        r.directNodeExtremum->valueOnEdge &&
        (r.directNodeExtremum->secondHop
            ? edge.edgeLabel == r.directNodeExtremum->secondHop->edge &&
              edge.srcLabel == r.directNodeExtremum->secondHop->source &&
              edge.dstLabel == r.directNodeExtremum->secondHop->destination
            : edge.edgeLabel == r.directNodeExtremum->edge &&
              edge.srcLabel == r.directNodeExtremum->source &&
              edge.dstLabel == r.directNodeExtremum->destination) &&
        prop_id == r.directNodeExtremum->valueProperty &&
        !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
      auto& plan = *r.directNodeExtremum;
      const auto stored = graph.GetVertexPropertyColumn(
          r.target, plan.targetProperty);
      const auto presence = graph.GetVertexPropertyColumn(
          r.target, plan.presenceProperty);
      const auto zero = get_default_value(plan.valueType);
      auto consider = [&](vid_t key) {
        const auto found = plan.pending.find(key);
        const auto current = found == plan.pending.end()
            ? stored->get_prop(key) : found->second;
        const auto present = presence->get_prop(key);
        const bool unordered = plan.valueType == DataTypeId::kFloat
            ? ((old_val.type() == plan.valueType && std::isnan(old_val.as_float())) ||
               (new_val.type() == plan.valueType && std::isnan(new_val.as_float())) ||
               (current.type() == plan.valueType && std::isnan(current.as_float())))
            : plan.valueType == DataTypeId::kDouble &&
              ((old_val.type() == plan.valueType && std::isnan(old_val.as_double())) ||
               (new_val.type() == plan.valueType && std::isnan(new_val.as_double())) ||
               (current.type() == plan.valueType && std::isnan(current.as_double())));
        if (old_val.type() != plan.valueType ||
            new_val.type() != plan.valueType ||
            current.type() != plan.valueType ||
            present.type() != DataTypeId::kInt64 || unordered ||
            (present.as_int64() != 0 && current == zero)) {
          r.affected[r.target].insert(key);
        } else if (plan.minimum ? new_val < current : current < new_val) {
          plan.pending[key] = new_val;
        } else if (old_val == current && new_val != current) {
          r.affected[r.target].insert(key);
        }
      };
      if (plan.secondHop) {
        const auto prior = graph.GetGenericIncomingGraphView(
            plan.destination, plan.source, plan.edge, ts);
        for (auto key : prior.get_edges(edge.src)) consider(key);
      } else {
        consider(plan.anchorIsSource ? edge.src : edge.dst);
      }
      r.dirty = !r.affected[r.target].empty() || !plan.pending.empty();
      return;
    }
    if (r.studyPairCountMin && r.initialized && !r.full &&
        (old_val.type() == DataTypeId::kInt32 ||
         old_val.type() == DataTypeId::kInt64) &&
        (new_val.type() == DataTypeId::kInt32 ||
         new_val.type() == DataTypeId::kInt64) &&
        std::all_of(r.affected.begin(), r.affected.end(),
                    [](const auto& entry) { return entry.second.empty(); }) &&
        !std::getenv("NEUG_DISABLE_STUDY_PAIR_COUNT_MIN") &&
        !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
      auto& proof = *r.studyPairCountMin;
      if (edge.edgeLabel == proof.study &&
          edge.srcLabel == proof.person &&
          edge.dstLabel == proof.university &&
          prop_id == proof.yearProperty) {
        const auto identity =
            std::tuple{edge.src, edge.dst, edge.oeOffset};
        const bool repeated = proof.changedStudyEdges.contains(identity);
        bool touched = false;
        const double before = old_val.type() == DataTypeId::kInt32
            ? double(old_val.as_int32()) : double(old_val.as_int64());
        const double after = new_val.type() == DataTypeId::kInt32
            ? double(new_val.as_int32()) : double(new_val.as_int64());
        const auto knowsOut = graph.GetGenericOutgoingGraphView(
            proof.person, proof.person, proof.knows, ts);
        const auto knowsIn = graph.GetGenericIncomingGraphView(
            proof.person, proof.person, proof.knows, ts);
        const auto study = graph.GetGenericOutgoingGraphView(
            proof.person, proof.university, proof.study, ts);
        const auto yearName = graph.schema()
            .get_edge_schema(proof.person, proof.university, proof.study)
            ->get_property_name(proof.yearProperty);
        const auto years = graph.GetEdgeDataAccessor(
            proof.person, proof.university, proof.study, yearName);
        const auto minName = graph.schema()
            .get_edge_schema(proof.person, proof.person, proof.knows)
            ->get_property_name(proof.minProperty);
        const auto storedMin = graph.GetEdgeDataAccessor(
            proof.person, proof.person, proof.knows, minName);
        phmap::flat_hash_set<uint64_t> seen;
        auto record = [&](vid_t source, vid_t destination) {
          const uint64_t key = (uint64_t(source) << 32) | destination;
          if (!seen.insert(key).second) return;
          const auto other = source == edge.src ? destination : source;
          const auto peers = study.get_edges(other);
          for (auto peer = peers.begin(); peer != peers.end(); ++peer) {
            if (peer.get_vertex() != edge.dst) continue;
            touched = true;
            proof.pendingPairs.insert(key);
            if (repeated) proof.dirtyMinPairs.insert(key);
            if (source == destination) {
              proof.dirtyMinPairs.insert(key);
              continue;
            }
            const auto value = years.get_data(peer);
            if (value.type() != DataTypeId::kInt32 &&
                value.type() != DataTypeId::kInt64) {
              proof.dirtyMinPairs.insert(key);
              continue;
            }
            const double peerYear = value.type() == DataTypeId::kInt32
                ? double(value.as_int32()) : double(value.as_int64());
            const double oldGap = std::abs(before - peerYear);
            const double newGap = std::abs(after - peerYear);
            auto [candidate, added] =
                proof.insertedMinCandidates.try_emplace(key, newGap);
            if (!added) candidate->second = std::min(candidate->second, newGap);
            bool found = false;
            const auto carriers = knowsOut.get_edges(source);
            for (auto carrier = carriers.begin(); carrier != carriers.end(); ++carrier) {
              if (carrier.get_vertex() != destination) continue;
              found = true;
              const auto current = storedMin.get_data(carrier);
              if (current.type() != DataTypeId::kDouble ||
                  current.as_double() == oldGap)
                proof.dirtyMinPairs.insert(key);
            }
            if (!found) proof.dirtyMinPairs.insert(key);
          }
        };
        for (auto neighbor : knowsOut.get_edges(edge.src))
          record(edge.src, neighbor);
        for (auto neighbor : knowsIn.get_edges(edge.src))
          record(neighbor, edge.src);
        if (touched) proof.changedStudyEdges.insert(identity);
        if (!proof.pendingPairs.empty()) r.dirty = true;
        return;
      }
    }
    MarkSourceAffected(graph, ts, edge.srcLabel, edge.src);
    MarkSourceAffected(graph, ts, edge.dstLabel, edge.dst);
    return;
  }
  std::vector<Derivation> candidates;
  // Property changes do not change topology. Complete from an endpoint
  // without applying the new predicate, retaining the exact changed edge.
  for (size_t pos = 0; pos < path_edges_.size(); ++pos) {
    const auto& hop = path_edges_[pos];
    if (std::find(hop.edge_labels.begin(), hop.edge_labels.end(), edge.edgeLabel) ==
        hop.edge_labels.end())
      continue;
    const auto& rel = pattern_ir_.relsInfo[pos];
    auto collect = [&](vid_t vertex, label_t label) {
      auto matches = CompleteAnchoredMatchFromNode(
          graph, ts, rel.srcNodeIdx, vertex, label, false);
      for (auto& deriv : matches)
        if (pos < deriv.relationIdentities.size() &&
            deriv.relationIdentities[pos] == edge)
          candidates.push_back(std::move(deriv));
    };
    collect(hop.is_outgoing ? edge.src : edge.dst,
            hop.is_outgoing ? edge.srcLabel : edge.dstLabel);
    if (rel.edgeType == common::EdgeType::UNDIRECTED)
      collect(hop.is_outgoing ? edge.dst : edge.src,
              hop.is_outgoing ? edge.dstLabel : edge.srcLabel);
  }
  deduplicateDerivations(candidates);
  if (candidates.empty())
    return;
  ApplyPropertyChange(graph, ts, candidates,
      [&](const Derivation& deriv) {
        std::vector<uint32_t> tags;
        for (uint32_t pos = 0; pos < deriv.relationIdentities.size(); ++pos)
          if (deriv.relationIdentities[pos] == edge)
            tags.push_back(static_cast<uint32_t>(pattern_ir_.nodesInfo.size()) + pos);
        return tags;
      }, name, old_val, new_val, txn, alloc);
}

void PatternMaterializedIndex::OnEdgePropertyChanged(
    PropertyGraph& graph, timestamp_t ts, const PhysicalEdgeIdentity& edge,
    int prop_id, const Property& old_val, const Property& new_val, Allocator* alloc) {
  OnEdgePropertyChangedImpl(graph, ts, edge, prop_id, old_val, new_val, nullptr, alloc);
}

void PatternMaterializedIndex::OnEdgePropertyChanged(
    UpdateTransaction& txn, const PhysicalEdgeIdentity& edge, int prop_id,
    const Property& old_val, const Property& new_val) {
  OnEdgePropertyChangedImpl(txn.graph(), txn.timestamp(), edge, prop_id,
                            old_val, new_val, &txn, &txn.getAllocator());
}

// ---------------------------------------------------------------------------
// ComputeContribution
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::MaintainZeroHopVertex(
    PropertyGraph& graph, timestamp_t ts, label_t label, vid_t vid,
    bool insert, UpdateTransaction* txn, Allocator* alloc) {
  if (!produced_edge_label_ ||
      std::find(zero_hop_vertex_labels_.begin(), zero_hop_vertex_labels_.end(), label) ==
          zero_hop_vertex_labels_.end())
    return;
  const auto edgeLabel = *produced_edge_label_;
  auto outgoing = graph.GetGenericOutgoingGraphView(label, label, edgeLabel, ts);
  auto edges = outgoing.get_edges(vid);
  bool exists = false;
  for (auto edge = edges.begin(); edge != edges.end(); ++edge)
    exists |= edge.get_vertex() == vid;
  if (exists == insert) return;
  if (insert) {
    const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions{
        {vid, vid, {}}};
    if (txn) {
      const auto status = txn->BatchAddEdges(label, label, edgeLabel, additions);
      if (!status.ok()) THROW_RUNTIME_ERROR("Zero-hop FILL insert failed: " + status.ToString());
    } else if (fill_registry_ && alloc) {
      fill_registry_->CascadeBatchAddEdges(graph, ts, label, label, edgeLabel, additions, *alloc);
    } else {
      if (!alloc) THROW_RUNTIME_ERROR("Zero-hop FILL insert needs an allocator");
      graph.BatchAddEdges(label, label, edgeLabel, additions, ts, *alloc);
    }
  } else {
    const std::vector<std::tuple<vid_t, vid_t>> deletions{{vid, vid}};
    if (txn) {
      const auto status = txn->BatchDeleteEdges(label, label, edgeLabel, deletions);
      if (!status.ok()) THROW_RUNTIME_ERROR("Zero-hop FILL delete failed: " + status.ToString());
    } else if (fill_registry_) {
      fill_registry_->CascadeBatchDeleteEdges(graph, ts, label, label, edgeLabel, deletions, alloc);
    } else {
      const auto status = graph.BatchDeleteEdges(label, label, edgeLabel, deletions);
      if (!status.ok()) THROW_RUNTIME_ERROR("Zero-hop FILL delete failed: " + status.ToString());
    }
  }
}

void PatternMaterializedIndex::OnVertexInserted(
    UpdateTransaction& txn, label_t label, vid_t vid) {
  MaintainZeroHopVertex(txn.graph(), txn.timestamp(), label, vid, true, &txn,
                        &txn.getAllocator());
}

void PatternMaterializedIndex::OnVertexDeleted(
    UpdateTransaction& txn, label_t label, vid_t vid) {
  MaintainZeroHopVertex(txn.graph(), txn.timestamp(), label, vid, false, &txn,
                        &txn.getAllocator());
}

void PatternMaterializedIndex::OnVertexInserted(
    PropertyGraph& graph, timestamp_t ts, label_t label, vid_t vid,
    Allocator& alloc) {
  MaintainZeroHopVertex(graph, ts, label, vid, true, nullptr, &alloc);
}

void PatternMaterializedIndex::OnVertexDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t label, vid_t vid,
    Allocator* alloc) {
  MaintainZeroHopVertex(graph, ts, label, vid, false, nullptr, alloc);
}

Property PatternMaterializedIndex::ComputeContribution(
    PropertyGraph& graph, timestamp_t ts, const AggregateColumnInfo& col,
    const Derivation& deriv) {
  if (col.isFinalizer) {
    return Property();
  }
  switch (col.funcType) {
  case AggregateFuncType::kCount:
    return Property::from_int64(1);

  case AggregateFuncType::kMin:
  case AggregateFuncType::kMax:
  case AggregateFuncType::kSum: {
    // Label-based CASE expression evaluation.
    if (!col.labelCheckNodePos.empty()) {
      for (size_t ci = 0; ci < col.labelCheckNodePos.size(); ++ci) {
        uint32_t nodePos = col.labelCheckNodePos[ci];
        vid_t nodeVid = deriv.nodeVids[nodePos];
        if (nodeVid == kInvalidVid)
          continue;

        // Use the vertex label resolved during CompleteAnchoredMatch
        // instead of GetOid.  GetOid is unreliable for label checks
        // because local vertex IDs are reused across different label
        // tables (e.g. COMMENT and POST), causing false positives.
        label_t actualLabel = (nodePos < deriv.nodeLabels.size())
                                  ? deriv.nodeLabels[nodePos]
                                  : std::numeric_limits<label_t>::max();
        if (actualLabel == std::numeric_limits<label_t>::max()) {
          // Fallback to GetOid only when label wasn't resolved.
          if (ci < col.labelCheckAllLabels.size() &&
              ci < col.labelCheckValue.size()) {
            for (label_t candidate : col.labelCheckAllLabels[ci]) {
              std::string labelName =
                  graph.schema().get_vertex_label_name(candidate);
              if (labelName == col.labelCheckValue[ci]) {
                try {
                  graph.GetOid(candidate, nodeVid, ts);
                  return Property::from_double(col.labelMatchContrib);
                } catch (const std::exception& e) {
                  LOG(WARNING) << "ApplyRelDelta: exception: " << e.what();
                }
              }
            }
          }
          continue;
        }

        // Check the resolved label against the expected label value.
        if (ci < col.labelCheckValue.size()) {
          std::string actualLabelName =
              graph.schema().get_vertex_label_name(actualLabel);
          if (actualLabelName == col.labelCheckValue[ci]) {
            return Property::from_double(col.labelMatchContrib);
          }
        }
      }
      return Property::from_double(col.labelDefaultContrib);
    }

    // Simple SUM(property): read source property value.
    vid_t srcVid = deriv.nodeVids[col.sourceNodePos];
    if (srcVid == kInvalidVid) {
      return Property();
    }

    if (col.sourcePropId == kSourcePropIsOid) {
      return graph.GetOid(col.sourceLabel, srcVid, ts);
    }
    auto srcCol =
        graph.GetVertexPropertyColumn(col.sourceLabel, col.sourcePropId);
    if (!srcCol) {
      return Property();
    }
    return srcCol->get_prop(srcVid);
  }
  }

  return Property();
}

// ---------------------------------------------------------------------------
// ApplyNodeAggregateDeltas
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::ApplyNodeAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<Derivation>& derivations, int64_t sign,
    UpdateTransaction* txn) {
  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);

  for (const auto& deriv : derivations) {
    vid_t anchorVid = deriv.nodeVids[anchor_pos_];
    if (anchorVid == kInvalidVid)
      continue;

    const bool startsNewGroup = StartsNewNodeAggregateGroup(
        graph, anchorVid, Property::from_int64(1), sign);

    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.targetPropId < 0)
        continue;
      Property contribution =
          ComputeContributionWithAst(graph, ts, col, deriv, &boundAsts, ci);
      if (contribution.type() == DataTypeId::kEmpty) {
        if (!startsNewGroup)
          continue;
        contribution = get_default_value(col.targetType);
      }

      auto colBase =
          graph.GetVertexPropertyColumn(anchor_label_, col.targetPropId);
      Property curVal;
      if (!startsNewGroup && colBase)
        curVal = colBase->get_prop(anchorVid);

      Property newVal = TypedAdd(curVal, contribution, sign, col.targetType,
                                 col.wrapsSignedArithmetic);
      ValidateStoredAggregateCount(target_name_, col, curVal, contribution,
                                   sign, newVal, anchorVid);
      if (txn) {
        txn->UpdateVertexProperty(anchor_label_, anchorVid, col.targetPropId,
                                  newVal);
      } else {
        graph.UpdateVertexProperty(anchor_label_, anchorVid, col.targetPropId,
                                   newVal, ts);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// ApplyRelAggregateDeltas
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::ApplyRelAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<Derivation>& derivations, int64_t sign,
    UpdateTransaction* txn) {
  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);
  RelDeltaMap deltas;
  for (const auto& deriv : derivations) {
    const uint64_t key = (static_cast<uint64_t>(deriv.nodeVids[anchor_src_pos_]) << 32) |
                         deriv.nodeVids[anchor_dst_pos_];
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.targetPropName.empty() || col.isFinalizer)
        continue;
      auto value = ComputeContributionWithAst(graph, ts, col, deriv, &boundAsts, ci);
      if (value.type() != DataTypeId::kEmpty)
        deltas[key].emplace_back(col.targetPropName, value, col.targetType);
    }
  }
  ApplyMergedRelAggregateDeltas(graph, ts, deltas, sign, txn,
                               txn ? &txn->getAllocator() : nullptr);
}

// ---------------------------------------------------------------------------
// OnEdgeInserted / OnEdgeDeleted
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::OnEdgeInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, vid_t src, vid_t dst, Allocator& alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, {{src, dst}}));
    return;
  }
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty()) {
    ApplyExistentialAggregateDeltas(graph, ts,
        EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, {{src, dst}}), +1, nullptr, &alloc);
    return;
  }
  if (!distinct_neighbor_columns_.empty()) {
    RefreshDistinctNeighborCounts(graph, ts,
        EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label, dst_label, {{src, dst}}),
        +1, nullptr);
    return;
  }
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgeInserted(graph, ts, edge_label, src_label, dst_label,
                                 src, dst, alloc);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::REL)) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/+1, nullptr,
                                 &alloc);
    dispatchStrategies();
    return;
  }
  if (grouped_count_node_pos_) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchGroupedCountMax(graph, ts, changes, +1, nullptr);
    dispatchStrategies();
    return;
  }
  static std::atomic<uint64_t> totalCalls{0}, nonEmptyCalls{0};
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;

    auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src, dst,
                                             src_label, dst_label);
    totalCalls++;
    if (!derivations.empty())
      nonEmptyCalls++;

    if (derivations.empty())
      continue;

    if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
      ApplyNodeAggregateDeltas(graph, ts, derivations, /*sign=*/+1);
    } else {
      ApplyRelAggregateDeltas(graph, ts, derivations, /*sign=*/+1);
    }
  }
  LOG_EVERY_N(INFO, 5000) << "OnEdgeInserted stats: totalCalls=" << totalCalls
                          << " nonEmptyCalls=" << nonEmptyCalls;
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgeDeleted(PropertyGraph& graph,
                                             timestamp_t ts, label_t edge_label,
                                             label_t src_label,
                                             label_t dst_label, vid_t src,
                                             vid_t dst, Allocator* alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, {{src, dst}}));
    return;
  }
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty()) {
    ApplyExistentialAggregateDeltas(graph, ts,
        EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, {{src, dst}}), -1, nullptr, alloc);
    return;
  }
  if (!distinct_neighbor_columns_.empty())
    THROW_RUNTIME_ERROR("DISTINCT count deletion requires the physical-edge event API");
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgeDeleted(graph, ts, edge_label, src_label, dst_label,
                                src, dst);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::REL)) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/-1, nullptr, alloc);
    dispatchStrategies();
    return;
  }
  if (grouped_count_node_pos_) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchGroupedCountMax(graph, ts, changes, -1, nullptr);
    dispatchStrategies();
    return;
  }
  static std::atomic<uint64_t> totalDelCalls{0}, nonEmptyDelCalls{0};
  bool anyNonEmpty = false;
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;

    auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src, dst,
                                             src_label, dst_label);
    if (!derivations.empty())
      anyNonEmpty = true;

    if (derivations.empty())
      continue;

    if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
      ApplyNodeAggregateDeltas(graph, ts, derivations, /*sign=*/-1);
    } else {
      ApplyRelAggregateDeltas(graph, ts, derivations, /*sign=*/-1);
    }
  }
  totalDelCalls++;
  if (anyNonEmpty)
    nonEmptyDelCalls++;
  LOG_EVERY_N(INFO, 5000) << "OnEdgeDeleted stats: totalDelCalls="
                          << totalDelCalls
                          << " nonEmptyDelCalls=" << nonEmptyDelCalls;
  dispatchStrategies();
}

// ---------------------------------------------------------------------------
// PatternMaterializedIndex — server (MVCC) overrides (Issue 10 fix)
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::OnEdgeInserted(UpdateTransaction& txn,
                                              label_t edge_label,
                                              label_t src_label,
                                              label_t dst_label, vid_t src,
                                              vid_t dst) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, {{src, dst}}));
    return;
  }
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty()) {
    ApplyExistentialAggregateDeltas(txn.graph(), txn.timestamp(),
        EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, {{src, dst}}), +1, &txn, &txn.getAllocator());
    return;
  }
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  if (!distinct_neighbor_columns_.empty()) {
    RefreshDistinctNeighborCounts(graph, ts,
        EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label, dst_label, {{src, dst}}),
        +1, &txn);
    return;
  }
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgeInserted(txn, edge_label, src_label, dst_label, src,
                                 dst);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::REL)) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/+1, &txn);
    dispatchStrategies();
    return;
  }
  if (grouped_count_node_pos_) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchGroupedCountMax(graph, ts, changes, +1, &txn);
    dispatchStrategies();
    return;
  }
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;

    auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src, dst,
                                             src_label, dst_label);
    if (derivations.empty())
      continue;

    if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
      ApplyNodeAggregateDeltas(graph, ts, derivations, /*sign=*/+1, &txn);
    } else {
      // REL FILL: apply deltas directly to graph (edge property writes
      // through txn require per-edge offsets — tracked for Issue 13).
      ApplyRelAggregateDeltas(graph, ts, derivations, /*sign=*/+1, &txn);
    }
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgeDeleted(UpdateTransaction& txn,
                                             label_t edge_label,
                                             label_t src_label,
                                             label_t dst_label, vid_t src,
                                             vid_t dst) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, {{src, dst}}));
    return;
  }
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty()) {
    ApplyExistentialAggregateDeltas(txn.graph(), txn.timestamp(),
        EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, {{src, dst}}), -1, &txn, &txn.getAllocator());
    return;
  }
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  if (!distinct_neighbor_columns_.empty())
    THROW_RUNTIME_ERROR("DISTINCT count deletion requires the physical-edge event API");
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgeDeleted(txn, edge_label, src_label, dst_label, src,
                                dst);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::REL)) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/-1, &txn);
    dispatchStrategies();
    return;
  }
  if (grouped_count_node_pos_) {
    auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                       src_label, dst_label, {{src, dst}});
    ApplyBatchGroupedCountMax(graph, ts, changes, -1, &txn);
    dispatchStrategies();
    return;
  }
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;

    auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src, dst,
                                             src_label, dst_label);
    if (derivations.empty())
      continue;

    if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
      ApplyNodeAggregateDeltas(graph, ts, derivations, /*sign=*/-1, &txn);
    } else {
      ApplyRelAggregateDeltas(graph, ts, derivations, /*sign=*/-1, &txn);
    }
  }
  dispatchStrategies();
}

// ---------------------------------------------------------------------------
// PatternMaterializedIndex — batch implementations (L2a: anchor aggregation,
// L2b: source-VID sorting for CSR locality)
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::ApplyBatchGroupedCountMax(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn) {
  if (changes.empty()) return;
  std::vector<Derivation> changedWitnesses;
  for (size_t plan = 0; plan < traversal_plans_.size(); ++plan) {
    if (traversal_plans_[plan].edgeLabel != changes.front().identity.edgeLabel) continue;
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      auto matches = CompleteAnchoredMatch(graph, ts, plan, edge.src, edge.dst,
                                           edge.srcLabel, edge.dstLabel, &edge);
      changedWitnesses.insert(changedWitnesses.end(),
          std::make_move_iterator(matches.begin()), std::make_move_iterator(matches.end()));
    }
  }
  deduplicateDerivations(changedWitnesses);
  const auto groupPos = *grouped_count_node_pos_;
  using GroupCounts = std::unordered_map<uint64_t, int64_t>;
  auto groupKey = [groupPos](const Derivation& deriv) {
    return (static_cast<uint64_t>(deriv.nodeLabels[groupPos]) << 32) |
           static_cast<uint64_t>(deriv.nodeVids[groupPos]);
  };
  std::unordered_map<vid_t, GroupCounts> removed;
  for (const auto& deriv : changedWitnesses)
    ++removed[deriv.nodeVids[anchor_pos_]][groupKey(deriv)];
  const auto& column = aggregate_columns_.front();
  std::vector<std::pair<vid_t, Property>> updates;
  updates.reserve(removed.size());
  for (const auto& [anchor, delta] : removed) {
    GroupCounts counts;
    const auto current = CompleteAnchoredMatchFromNode(graph, ts, anchor_pos_,
                                                       anchor, anchor_label_);
    for (const auto& deriv : current) ++counts[groupKey(deriv)];
    // DELETE notification sees the pre-delete graph; INSERT sees post-insert.
    // Remove the union of deleted witnesses exactly once before taking MAX.
    if (sign < 0) {
      for (const auto& [group, amount] : delta) {
        auto& value = counts[group];
        if (value < amount) THROW_RUNTIME_ERROR("MAX_GROUP_COUNT negative subgroup count");
        value -= amount;
      }
    }
    int64_t maximum = 0;
    for (const auto& [unused, count] : counts) maximum = std::max(maximum, count);
    updates.emplace_back(anchor, Property::from_int64(maximum));
  }
  if (txn) {
    if (!txn->UpdateVertexPropertyBatch(anchor_label_, column.targetPropId, updates,
                                        max_maintenance_workers_))
      THROW_RUNTIME_ERROR("MAX_GROUP_COUNT property update failed");
  } else {
    for (const auto& [anchor, value] : updates)
      graph.UpdateVertexProperty(anchor_label_, anchor, column.targetPropId, value, ts);
  }
  if (fill_registry_)
    fill_registry_->RecordMaintenancePath(target_name_, "affected_anchor_recompute",
                                           changes.size(), updates.size());
}

bool PatternMaterializedIndex::RefreshDistinctNeighborCounts(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn) {
  if (distinct_neighbor_columns_.empty()) return false;
  if (changes.empty()) return true;
  const auto& rel = pattern_ir_.relsInfo[0];
  const bool outgoing = anchor_pos_ == (rel.edgeType == common::EdgeType::INCOMING
      ? rel.dstNodeIdx : rel.srcNodeIdx);
  const auto& hop = path_edges_[0];
  std::unordered_set<vid_t> anchors;
  for (const auto& event : changes) {
    const auto& e = event.identity;
    if ((outgoing ? e.srcLabel : e.dstLabel) == anchor_label_)
      anchors.insert(outgoing ? e.src : e.dst);
  }
  for (const auto anchor : anchors) {
    std::set<std::pair<label_t, vid_t>> neighbors;
    int64_t rows = 0;
    for (const auto edgeLabel : hop.edge_labels) {
      for (const auto& [srcLabel, dstLabel] : hop.physical_label_pairs) {
        if ((outgoing ? srcLabel : dstLabel) != anchor_label_ ||
            !graph.schema().has_edge_label(srcLabel, dstLabel, edgeLabel)) continue;
        const auto otherLabel = outgoing ? dstLabel : srcLabel;
        auto view = outgoing
            ? graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, edgeLabel, ts)
            : graph.GetGenericIncomingGraphView(dstLabel, srcLabel, edgeLabel, ts);
        std::unordered_map<vid_t, int64_t> multiplicities;
        for (auto it = view.get_edges(anchor).begin(); it != view.get_edges(anchor).end(); ++it)
          ++multiplicities[it.get_vertex()];
        if (sign < 0) {
          std::set<std::tuple<vid_t, vid_t, int32_t, int32_t>> deleted;
          for (const auto& event : changes) {
            const auto& e = event.identity;
            if (e.edgeLabel != edgeLabel || e.srcLabel != srcLabel || e.dstLabel != dstLabel ||
                (outgoing ? e.src : e.dst) != anchor) continue;
            if (e.oeOffset < 0 && e.ieOffset < 0)
              THROW_RUNTIME_ERROR("DISTINCT count deletion requires physical edge identity");
            if (!deleted.emplace(e.src, e.dst, e.oeOffset, e.ieOffset).second) continue;
            auto& count = multiplicities[outgoing ? e.dst : e.src];
            if (count <= 0) THROW_RUNTIME_ERROR("DISTINCT count deletion exceeds live edge multiplicity");
            --count;
          }
        }
        for (const auto& [neighbor, count] : multiplicities) {
          rows += count;
          if (count > 0) neighbors.emplace(otherLabel, neighbor);
        }
      }
    }
    for (const auto& col : aggregate_columns_) {
      if (col.targetPropId < 0) continue;
      const auto value = Property::from_int64(distinct_neighbor_columns_.contains(col.targetPropId)
          ? static_cast<int64_t>(neighbors.size()) : rows);
      if (txn) {
        if (!txn->UpdateVertexProperty(anchor_label_, anchor, col.targetPropId, value))
          THROW_RUNTIME_ERROR("Cannot maintain DISTINCT adjacency count");
      } else {
        auto status = graph.UpdateVertexProperty(anchor_label_, anchor, col.targetPropId, value, ts);
        if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
      }
    }
  }
  return true;
}

void PatternMaterializedIndex::ApplyBatchNodeAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign,
    UpdateTransaction* txn) {
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty()) {
    ApplyExistentialAggregateDeltas(graph, ts, sortedChanges, sign, txn,
                                    txn ? &txn->getAllocator() : nullptr);
    return;
  }
  if (sortedChanges.empty())
    return;
  if (grouped_count_node_pos_) {
    ApplyBatchGroupedCountMax(graph, ts, sortedChanges, sign, txn);
    return;
  }
  // A one-hop undirected COUNT needs both legal endpoint orientations, even
  // when compiling the anchored query exposes no relationship output alias.
  // Evaluate the whole notification once; the generic empty-step matcher must
  // not turn a reversed, wrong-label binding into a second contribution.
  if (pattern_ir_.nodesInfo.size() == 2 && pattern_ir_.relsInfo.size() == 1 &&
      pattern_ir_.relsInfo[0].edgeType == common::EdgeType::UNDIRECTED &&
      pattern_ir_.relsInfo[0].relType == common::QueryRelType::NON_RECURSIVE &&
      pattern_ir_.relsInfo[0].srcNodeIdx != pattern_ir_.relsInfo[0].dstNodeIdx &&
      predicate_expr_ == nullptr && !aggregate_columns_.empty() &&
      path_edges_.size() == 1 && path_edges_[0].physical_label_pairs.size() == 1 &&
      path_edges_[0].edge_labels.size() == 1 &&
      node_all_labels_.size() == 2 && node_all_labels_[0].size() == 1 &&
      node_all_labels_[1].size() == 1 &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& col) {
                    return col.funcType == AggregateFuncType::kCount && !col.astExpr &&
                           !col.isFinalizer && col.targetPropId >= 0 &&
                           col.targetType == DataTypeId::kInt64;
                  })) {
    const auto& table = sortedChanges.front().identity;
    const auto pair = path_edges_[0].physical_label_pairs.front();
    const bool tableMatches = table.edgeLabel == path_edges_[0].edge_labels.front() &&
        table.srcLabel == pair.first && table.dstLabel == pair.second;
    if (tableMatches && std::all_of(sortedChanges.begin(), sortedChanges.end(),
        [&](const auto& change) {
          return change.identity.valid() && change.identity.edgeLabel == table.edgeLabel &&
                 change.identity.srcLabel == table.srcLabel && change.identity.dstLabel == table.dstLabel;
        })) {
      auto rows = MatchDegreeCountFastPath(sortedChanges.data(), sortedChanges.size(),
          pattern_ir_, traversal_plans_.front(), aggregate_columns_, false,
          anchor_label_, graph.LidNum(anchor_label_), max_maintenance_workers_);
      FlushAggregatedNodeWriteback(graph, ts, rows, sign, txn);
      if (fill_registry_) fill_registry_->RecordMaintenancePath(
          target_name_, "anchored_degree", sortedChanges.size(), rows.size());
      return;
    }
  }
  // Keep existing BI paths unchanged: only undirected two-hop NODE counts
  // can use the factored batch delta. Its complete eligibility check also
  // excludes predicates, expression aggregates and multi-label patterns.
  if (pattern_ir_.relsInfo.size() == 2 &&
      pattern_ir_.relsInfo[0].edgeType == common::EdgeType::UNDIRECTED &&
      pattern_ir_.relsInfo[1].edgeType == common::EdgeType::UNDIRECTED &&
      TryApplyTwoHopCountNodeFastPath(graph, ts, sortedChanges, sign, txn))
    return;
  if (pattern_ir_.relsInfo.size() == 2 &&
      pattern_ir_.relsInfo[0].edgeType != common::EdgeType::UNDIRECTED &&
      pattern_ir_.relsInfo[1].edgeType != common::EdgeType::UNDIRECTED &&
      TryApplyDirectedTwoHopDegreeCountNodeFastPath(graph, ts, sortedChanges, sign, txn))
    return;
  const auto& eventTable = sortedChanges.front().identity;
  const auto edge_label = eventTable.edgeLabel;
  const bool recursive_event =
      std::any_of(traversal_plans_.begin(), traversal_plans_.end(),
                  [&](const CompiledTraversalPlan& plan) {
                    return plan.edgeLabel == edge_label &&
                           pattern_ir_.relsInfo[plan.eventEdgeIdx].relType !=
                               common::QueryRelType::NON_RECURSIVE;
                  });
  bool anchored_event = false;
  if (anchored_runtime_ != nullptr) {
    for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
      if (traversal_plans_[planIdx].edgeLabel == edge_label &&
          planIdx < anchored_runtime_->occurrences.size() &&
          anchored_runtime_->occurrences[planIdx] != nullptr) {
        anchored_event = true;
        break;
      }
    }
  }
  const auto matching_occurrences =
      std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                    [&](const CompiledTraversalPlan& plan) {
                      return plan.edgeLabel == edge_label;
                    });
  // Recursive events and repeated occurrences of the same edge label can
  // make different batch events/plans produce the same complete derivation.
  // The serial path unions them globally before applying a delta;
  // worker-local maps cannot safely perform that union.
  if (!row_count_column_.empty() || anchored_event || recursive_event || matching_occurrences > 1 ||
      sortedChanges.size() < kParallelThreshold) {
    ApplyBatchNodeAggregateDeltasSerial(graph, ts, sortedChanges, sign, txn);
  } else {
    auto sortedEdges = EdgeChangeEndpoints(sortedChanges);
    ApplyBatchNodeAggregateDeltasParallel(graph, ts, sortedEdges, edge_label,
                                          eventTable.srcLabel,
                                          eventTable.dstLabel, sign, txn);
  }
}

void PatternMaterializedIndex::ApplyBatchNodeAggregateDeltasSerial(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign,
    UpdateTransaction* txn) {
  if (sortedChanges.empty())
    return;
  const auto& eventTable = sortedChanges.front().identity;
  const auto edge_label = eventTable.edgeLabel;
  bool hasAnchoredOccurrence = false;
  if (anchored_runtime_ != nullptr) {
    for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
      if (traversal_plans_[planIdx].edgeLabel == edge_label &&
          planIdx < anchored_runtime_->occurrences.size() &&
          anchored_runtime_->occurrences[planIdx] != nullptr) {
        hasAnchoredOccurrence = true;
        break;
      }
    }
  }
  // Prefer the anchored query pipeline when it exists. That lets PlanParser
  // consume MaintenanceEventInput + Project/GroupBy with the same fusion
  // mechanism as the full query path (for example BI6 CreatorLikes), instead
  // of shadowing it with maintenance-layer shape checks.
  if (!hasAnchoredOccurrence) {
    if (TryApplyOneHopCountNodeFastPath(graph, ts, sortedChanges, sign, txn)) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "legacy", sortedChanges.size(), 0);
      return;
    }
    if (TryApplyDirectedTwoHopDegreeCountNodeFastPath(graph, ts, sortedChanges,
                                                     sign, txn)) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "legacy", sortedChanges.size(), 0);
      return;
    }
    if (TryApplyTwoHopCountNodeFastPath(graph, ts, sortedChanges, sign, txn)) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "legacy", sortedChanges.size(), 0);
      return;
    }
  }
  // Phase 1: Collect all derivations, evaluate each AST column once over the
  // whole batch (multi-row Context, GeneralExpr pattern), then accumulate
  // deltas per anchor. Key = anchor_vid, Value = list of (targetPropId,
  // contribution, targetType).
  std::unordered_map<vid_t, std::vector<std::tuple<int, Property, DataTypeId>>>
      anchor_deltas;

  std::shared_ptr<const EdgeOwnershipMap> batchOwnership;
  const size_t matchingOccurrences =
      std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                    [edge_label](const auto& plan) {
                      return plan.edgeLabel == edge_label;
                    });
  if (matchingOccurrences > 1) {
    batchOwnership = BuildEdgeOwnershipMap(sortedChanges);
  }

  // Compute all ownership-filtered occurrences before any writeback. A
  // failure in one occurrence invalidates every partial result in this batch.
  std::vector<std::optional<std::vector<AggregatedTargetRow>>>
      preparedAggregates(traversal_plans_.size());
  bool allAggregated = batchOwnership != nullptr;
  if (batchOwnership) {
    for (size_t i = 0; i < traversal_plans_.size(); ++i) {
      if (traversal_plans_[i].edgeLabel != edge_label)
        continue;
      preparedAggregates[i] = MatchAnchoredBatchAggregatedWithPipeline(
          graph, ts, i, sortedChanges, batchOwnership);
      if (!preparedAggregates[i]) {
        allAggregated = false;
        break;
      }
    }
    VLOG(1) << "Repeated-occurrence batch " << target_name_
            << (allAggregated ? " aggregated" : " derivation fallback");
  }

  std::vector<Derivation> allDerivs;
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;
    auto aggregatedRows =
        batchOwnership ? (allAggregated ? std::move(preparedAggregates[planIdx])
                                        : std::nullopt)
                       : MatchAnchoredBatchAggregatedWithPipeline(
                             graph, ts, planIdx, sortedChanges, nullptr);
    if (aggregatedRows.has_value()) {
      if (batchOwnership && fill_registry_)
        fill_registry_->RecordMaintenancePath(target_name_, "anchored_aggregate",
                                               sortedChanges.size(), aggregatedRows->size());
      // The pipeline and the slice merge already produced per-target-key
      // column sums; build the final (vid, new value) pairs in parallel and
      // flush one batched transaction write per column. No serial map
      // accumulation remains on the critical path.
      FlushAggregatedNodeWriteback(graph, ts, *aggregatedRows, sign, txn);
      continue;
    }
    auto pipelineDerivations = MatchAnchoredBatchWithPipeline(
        graph, ts, planIdx, sortedChanges);
    if (pipelineDerivations.has_value()) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "anchored_derivation", sortedChanges.size(), pipelineDerivations->size());
      for (auto& deriv : *pipelineDerivations) {
        if (deriv.nodeVids[anchor_pos_] != kInvalidVid)
          allDerivs.push_back(std::move(deriv));
      }
      continue;
    }
    if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "legacy", sortedChanges.size(), 0);
    for (const auto& change : sortedChanges) {
      const auto& edge = change.identity;
      auto derivations = CompleteAnchoredMatch(
          graph, ts, planIdx, edge.src, edge.dst, edge.srcLabel,
          edge.dstLabel, &edge);
      for (auto& deriv : derivations) {
        vid_t anchorVid = deriv.nodeVids[anchor_pos_];
        if (anchorVid == kInvalidVid)
          continue;
        allDerivs.push_back(std::move(deriv));
      }
    }
  }
  if (allDerivs.empty() && anchor_deltas.empty())
    return;
  // Batch DELETE is evaluated before any physical edge is removed and batch
  // INSERT after all edges are present.  A derivation containing two changed
  // edges must therefore contribute once (set union), not once per event or
  // per matching pattern-edge occurrence.
  deduplicateDerivations(allDerivs);

  std::vector<vid_t> anchorVids;
  anchorVids.reserve(allDerivs.size());
  for (const auto& deriv : allDerivs) {
    anchorVids.push_back(deriv.nodeVids[anchor_pos_]);
  }

  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);

  // Per-column contribution vectors over all rows (AST columns only; legacy
  // columns are computed per row below).
  std::vector<std::vector<Property>> batchContribs(aggregate_columns_.size());
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    if (boundAsts[ci] == nullptr)
      continue;
    batchContribs[ci] = EvalAstContributionsBatch(
        pattern_ir_, aggregate_columns_[ci], allDerivs, *boundAsts[ci]);
  }

  for (size_t r = 0; r < allDerivs.size(); ++r) {
    vid_t anchorVid = anchorVids[r];
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.targetPropId < 0)
        continue;
      Property contrib;
      if (boundAsts[ci] != nullptr) {
        contrib = std::move(batchContribs[ci][r]);
      } else {
        contrib = ComputeContribution(graph, ts, col, allDerivs[r]);
      }
      if (contrib.type() == DataTypeId::kEmpty)
        continue;
      anchor_deltas[anchorVid].emplace_back(col.targetPropId,
                                            std::move(contrib), col.targetType);
    }
  }

  // Phase 2: Apply accumulated deltas per anchor (one read-modify-write per
  // anchor property, regardless of how many edges contributed to it).
  const bool profile = FillMaintenanceProfileEnabled();
  const auto writeback_start =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};
  uint64_t writebackWrites = 0;
  std::unordered_map<int, std::vector<std::pair<vid_t, Property>>>
      batchedUpdates;
  for (auto& [anchorVid, deltas] : anchor_deltas) {
    // Merge deltas for the same targetPropId.
    std::unordered_map<int, Property>
        merged;  // targetPropId → accumulated delta
    for (auto& [propId, contrib, targetType] : deltas) {
      auto it = merged.find(propId);
      if (it == merged.end()) {
        // First delta for this property: initialize with sign*contrib.
        merged[propId] = TypedAdd(Property(), contrib, sign, targetType,
                                  wrapsNodeAggregate(propId));
      } else {
        // Accumulate: it->second = it->second + sign * contrib.
        it->second = TypedAdd(it->second, contrib, sign, targetType,
                              wrapsNodeAggregate(propId));
      }
    }

    const auto rows =
        row_count_column_index_
            ? merged.find(
                  aggregate_columns_[*row_count_column_index_].targetPropId)
            : merged.end();
    const bool startsNewGroup =
        rows != merged.end() &&
        StartsNewNodeAggregateGroup(graph, anchorVid, rows->second, +1);
    // Snapshot absence before any column write, including the hidden count.
    // An omitted zero contribution must still initialize its target column.
    for (const auto& col : aggregate_columns_) {
      const int propId = col.targetPropId;
      const auto delta = merged.find(propId);
      if (propId < 0 || col.isFinalizer ||
          (delta == merged.end() && !startsNewGroup))
        continue;

      auto colBase = graph.GetVertexPropertyColumn(anchor_label_, propId);
      Property curVal;
      if (!startsNewGroup && colBase)
        curVal = colBase->get_prop(anchorVid);

      Property newVal =
          TypedAdd(curVal,
                   delta == merged.end() ? get_default_value(col.targetType)
                                         : delta->second,
                   /*sign=*/+1, col.targetType,
                   col.wrapsSignedArithmetic);
      ValidateStoredAggregateCount(
          target_name_, col, curVal,
          delta == merged.end() ? get_default_value(col.targetType)
                                : delta->second,
          +1, newVal, anchorVid);
      if (txn) {
        batchedUpdates[propId].emplace_back(anchorVid, std::move(newVal));
      } else {
        graph.UpdateVertexProperty(anchor_label_, anchorVid, propId, newVal,
                                   ts);
      }
      ++writebackWrites;
    }
  }
  // One transaction batch call per target property hoists the per-element
  // schema lookups and type checks out of the writeback loop.
  for (auto& [propId, updates] : batchedUpdates) {
    if (!txn->UpdateVertexPropertyBatch(anchor_label_, propId, updates,
                                           max_maintenance_workers_)) {
      THROW_RUNTIME_ERROR(common::stringFormat(
          "Batch vertex property update failed for FILL target {} column {}",
          target_name_, propId));
    }
  }
  if (profile) {
    const auto writeback_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - writeback_start)
            .count();
    g_fill_maintenance_profile.writeback_ns.fetch_add(
        writeback_ns, std::memory_order_relaxed);
    g_fill_maintenance_profile.writeback_writes.fetch_add(
        writebackWrites, std::memory_order_relaxed);
    LOG(INFO) << "FillMaintenanceProfile[" << target_name_
              << "] batch: match_ns="
              << g_fill_maintenance_profile.match_ns.load(
                     std::memory_order_relaxed)
              << " writeback_ns="
              << g_fill_maintenance_profile.writeback_ns.load(
                     std::memory_order_relaxed)
              << " merge_ns="
              << g_fill_maintenance_profile.merge_ns.load(
                     std::memory_order_relaxed)
              << " count_ns="
              << g_fill_maintenance_profile.count_ns.load(
                     std::memory_order_relaxed)
              << " batches="
              << g_fill_maintenance_profile.batches.load(
                     std::memory_order_relaxed)
              << " pipeline_rows="
              << g_fill_maintenance_profile.pipeline_rows.load(
                     std::memory_order_relaxed)
              << " writeback_writes="
              << g_fill_maintenance_profile.writeback_writes.load(
                     std::memory_order_relaxed);
  }
}

void PatternMaterializedIndex::ApplyBatchNodeAggregateDeltasParallel(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<std::pair<vid_t, vid_t>>& sortedEdges, label_t edge_label,
    label_t src_label, label_t dst_label, int64_t sign,
    UpdateTransaction* txn) {
  if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "legacy", sortedEdges.size(), 0);
  const size_t num_edges = sortedEdges.size();

  // Cap at the database's configured worker count and ensure each worker has
  // enough edges to amortize thread creation.
  auto num_threads = std::min<size_t>(
      max_maintenance_workers_,
      (num_edges + kMinEdgesPerThread - 1) / kMinEdgesPerThread);
  if (num_threads < 1)
    num_threads = 1;

  // Per-worker local anchor_deltas maps.
  // Type alias for readability.
  using DeltaMap =
      std::unordered_map<vid_t,
                         std::vector<std::tuple<int, Property, DataTypeId>>>;
  std::vector<DeltaMap> worker_deltas(num_threads);

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  for (size_t worker = 0; worker < num_threads; ++worker) {
    const size_t begin = num_edges * worker / num_threads;
    const size_t end = num_edges * (worker + 1) / num_threads;
    workers.emplace_back([&, worker, begin, end]() {
      try {
        auto& local = worker_deltas[worker];
        // Bound evaluators pre-resolve per-label property columns and are
        // read-only at eval time, but bind is not documented thread-safe —
        // bind a private copy per worker.
        std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
        BindAstColumns(graph, ts, boundAsts);

        // Collect this worker's derivations, then bulk-evaluate each AST
        // column over the whole worker row set (multi-row Context).
        std::vector<Derivation> allDerivs;
        std::vector<vid_t> anchorVids;
        for (size_t i = begin;
             i < end && !failed.load(std::memory_order_relaxed); ++i) {
          vid_t src = sortedEdges[i].first;
          vid_t dst = sortedEdges[i].second;
          for (size_t planIdx = 0; planIdx < traversal_plans_.size();
               ++planIdx) {
            const auto& plan = traversal_plans_[planIdx];
            if (plan.edgeLabel != edge_label)
              continue;

            auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src,
                                                     dst, src_label, dst_label);
            for (auto& deriv : derivations) {
              vid_t anchorVid = deriv.nodeVids[anchor_pos_];
              if (anchorVid == kInvalidVid)
                continue;
              anchorVids.push_back(anchorVid);
              allDerivs.push_back(std::move(deriv));
            }
          }
        }
        if (allDerivs.empty())
          return;

        std::vector<std::vector<Property>> batchContribs(
            aggregate_columns_.size());
        for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
          if (boundAsts[ci] == nullptr)
            continue;
          batchContribs[ci] = EvalAstContributionsBatch(
              pattern_ir_, aggregate_columns_[ci], allDerivs, *boundAsts[ci]);
        }

        for (size_t r = 0; r < allDerivs.size(); ++r) {
          vid_t anchorVid = anchorVids[r];
          for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
            const auto& col = aggregate_columns_[ci];
            if (col.targetPropId < 0)
              continue;
            Property contrib;
            if (boundAsts[ci] != nullptr) {
              contrib = std::move(batchContribs[ci][r]);
            } else {
              contrib = ComputeContribution(graph, ts, col, allDerivs[r]);
            }
            if (contrib.type() == DataTypeId::kEmpty)
              continue;
            local[anchorVid].emplace_back(col.targetPropId, std::move(contrib),
                                          col.targetType);
          }
        }
      } catch (const std::exception& e) {
        failed.store(true, std::memory_order_relaxed);
        std::lock_guard<std::mutex> guard(error_mutex);
        if (first_error.empty()) {
          first_error = e.what();
        }
      }
    });
  }

  for (auto& w : workers) {
    w.join();
  }

  if (failed.load(std::memory_order_relaxed)) {
    throw std::runtime_error(
        "ApplyBatchNodeAggregateDeltasParallel: worker failed: " + first_error);
  }

  // Merge all worker-local delta maps into a single map.
  // First, move worker 0's map as the base; then merge workers 1..N-1 into it.
  DeltaMap merged_deltas = std::move(worker_deltas[0]);
  for (size_t w = 1; w < num_threads; ++w) {
    for (auto& [anchorVid, deltas] : worker_deltas[w]) {
      auto& target = merged_deltas[anchorVid];
      if (target.empty()) {
        target = std::move(deltas);
      } else {
        target.insert(target.end(), std::make_move_iterator(deltas.begin()),
                      std::make_move_iterator(deltas.end()));
      }
    }
  }

  // Phase 2: Apply accumulated deltas per anchor (same as serial path).
  std::unordered_map<int, std::vector<std::pair<vid_t, Property>>>
      batchedUpdates;
  for (auto& [anchorVid, deltas] : merged_deltas) {
    // Merge deltas for the same targetPropId.
    std::unordered_map<int, Property>
        merged_props;  // targetPropId → accumulated delta
    for (auto& [propId, contrib, targetType] : deltas) {
      auto it = merged_props.find(propId);
      if (it == merged_props.end()) {
        merged_props[propId] = TypedAdd(Property(), contrib, sign, targetType,
                                      wrapsNodeAggregate(propId));
      } else {
        it->second = TypedAdd(it->second, contrib, sign, targetType,
                              wrapsNodeAggregate(propId));
      }
    }

    const auto rows =
        row_count_column_index_
            ? merged_props.find(
                  aggregate_columns_[*row_count_column_index_].targetPropId)
            : merged_props.end();
    const bool startsNewGroup =
        rows != merged_props.end() &&
        StartsNewNodeAggregateGroup(graph, anchorVid, rows->second, +1);
    for (const auto& col : aggregate_columns_) {
      const int propId = col.targetPropId;
      const auto delta = merged_props.find(propId);
      if (propId < 0 || col.isFinalizer ||
          (delta == merged_props.end() && !startsNewGroup))
        continue;

      auto colBase = graph.GetVertexPropertyColumn(anchor_label_, propId);
      Property curVal;
      if (!startsNewGroup && colBase)
        curVal = colBase->get_prop(anchorVid);

      Property newVal = TypedAdd(curVal,
                                 delta == merged_props.end()
                                     ? get_default_value(col.targetType)
                                     : delta->second,
                                 /*sign=*/+1, col.targetType,
                                 col.wrapsSignedArithmetic);
      ValidateStoredAggregateCount(
          target_name_, col, curVal,
          delta == merged_props.end() ? get_default_value(col.targetType)
                                      : delta->second,
          +1, newVal, anchorVid);
      if (txn) {
        batchedUpdates[propId].emplace_back(anchorVid, std::move(newVal));
      } else {
        graph.UpdateVertexProperty(anchor_label_, anchorVid, propId, newVal,
                                   ts);
      }
    }
  }
  for (auto& [propId, updates] : batchedUpdates) {
    if (!txn->UpdateVertexPropertyBatch(anchor_label_, propId, updates,
                                           max_maintenance_workers_)) {
      THROW_RUNTIME_ERROR(common::stringFormat(
          "Batch vertex property update failed for FILL target {} column {}",
          target_name_, propId));
    }
  }
}

bool PatternMaterializedIndex::IsExistingTargetRelTable(
    label_t edge_label, label_t src_label, label_t dst_label) const {
  if (fill_type_ != static_cast<uint8_t>(FillEntryType::REL) ||
      anchor_edge_pos_ == UINT32_MAX || edge_label != anchor_edge_label_ ||
      anchor_edge_pos_ >= path_edges_.size()) {
    VLOG(1) << "Existing target REL table check rejected for " << target_name_
            << ": fill_type=" << static_cast<uint32_t>(fill_type_)
            << " anchor_edge_pos=" << anchor_edge_pos_
            << " event_edge_label=" << static_cast<uint32_t>(edge_label)
            << " anchor_edge_label=" << static_cast<uint32_t>(anchor_edge_label_)
            << " path_edges=" << path_edges_.size();
    return false;
  }
  const auto& targetHop = path_edges_[anchor_edge_pos_];
  const bool matched =
      std::find(targetHop.physical_label_pairs.begin(),
                targetHop.physical_label_pairs.end(),
                std::pair<label_t, label_t>{src_label, dst_label}) !=
      targetHop.physical_label_pairs.end();
  if (!matched) {
    std::ostringstream pairs;
    for (const auto& [src, dst] : targetHop.physical_label_pairs) {
      pairs << " (" << static_cast<uint32_t>(src) << ","
            << static_cast<uint32_t>(dst) << ")";
    }
    VLOG(1) << "Existing target REL table check label-pair mismatch for "
            << target_name_
            << ": event=(" << static_cast<uint32_t>(src_label) << ","
            << static_cast<uint32_t>(dst_label) << ") target_pairs="
            << pairs.str();
  }
  return matched;
}

bool PatternMaterializedIndex::TryApplyExistingTargetRelInsert(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, UpdateTransaction* txn) {
  if (sortedChanges.empty())
    return true;
  const auto& table = sortedChanges.front().identity;
  if (!IsExistingTargetRelTable(table.edgeLabel, table.srcLabel,
                                table.dstLabel)) {
    return false;
  }
  if (aggregate_columns_.empty() || anchor_src_pos_ == UINT32_MAX ||
      anchor_dst_pos_ == UINT32_MAX) {
    VLOG(1) << "Existing target REL insert fast path rejected for "
            << target_name_ << ": invalid anchor metadata";
    return false;
  }
  for (const auto& col : aggregate_columns_) {
    if (col.isFinalizer || col.targetPropName.empty() || col.targetPropId < 0) {
      VLOG(1) << "Existing target REL insert fast path rejected for "
              << target_name_ << ": unsupported target column";
      return false;
    }
    for (uint32_t tag : col.astTags) {
      if (tag >= pattern_ir_.nodesInfo.size()) {
        VLOG(1) << "Existing target REL insert fast path rejected for "
                << target_name_ << ": aggregate AST references rel tag "
                << tag;
        return false;
      }
    }
  }
  for (uint32_t tag : predicate_ast_tags_) {
    if (tag >= pattern_ir_.nodesInfo.size()) {
      VLOG(1) << "Existing target REL insert fast path rejected for "
              << target_name_ << ": predicate AST references rel tag " << tag;
      return false;
    }
  }

  // This initializer uses directed neighbor bags. Undirected occurrences
  // require canonical physical identities and both bindings in the pipeline.
  if (std::any_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
      [](const auto& rel) { return rel.edgeType == common::EdgeType::UNDIRECTED; }))
    return false;

  struct TargetTwoHopShape {
    uint32_t leftRel{UINT32_MAX};
    uint32_t rightRel{UINT32_MAX};
    uint32_t middleRel{UINT32_MAX};
    uint32_t leftNode{UINT32_MAX};
    uint32_t rightNode{UINT32_MAX};
  };

  auto otherEndpoint = [&](const common::RelInfo& rel,
                           uint32_t node) -> uint32_t {
    if (rel.srcNodeIdx == node)
      return static_cast<uint32_t>(rel.dstNodeIdx);
    if (rel.dstNodeIdx == node)
      return static_cast<uint32_t>(rel.srcNodeIdx);
    return UINT32_MAX;
  };

  auto detectShape = [&]() -> std::optional<TargetTwoHopShape> {
    TargetTwoHopShape shape;
    for (uint32_t relIdx = 0; relIdx < pattern_ir_.relsInfo.size(); ++relIdx) {
      if (relIdx == anchor_edge_pos_)
        continue;
      const auto& rel = pattern_ir_.relsInfo[relIdx];
      if (rel.relType != common::QueryRelType::NON_RECURSIVE) {
        return std::nullopt;
      }
      const bool touchesSrc =
          rel.srcNodeIdx == anchor_src_pos_ || rel.dstNodeIdx == anchor_src_pos_;
      const bool touchesDst =
          rel.srcNodeIdx == anchor_dst_pos_ || rel.dstNodeIdx == anchor_dst_pos_;
      if (touchesSrc && !touchesDst) {
        if (shape.leftRel != UINT32_MAX)
          return std::nullopt;
        shape.leftRel = relIdx;
        shape.leftNode = otherEndpoint(rel, anchor_src_pos_);
      } else if (touchesDst && !touchesSrc) {
        if (shape.rightRel != UINT32_MAX)
          return std::nullopt;
        shape.rightRel = relIdx;
        shape.rightNode = otherEndpoint(rel, anchor_dst_pos_);
      } else if (touchesSrc || touchesDst) {
        return std::nullopt;
      }
    }
    if (shape.leftRel == UINT32_MAX || shape.rightRel == UINT32_MAX ||
        shape.leftNode == UINT32_MAX || shape.rightNode == UINT32_MAX ||
        shape.leftNode == shape.rightNode) {
      return std::nullopt;
    }
    for (uint32_t relIdx = 0; relIdx < pattern_ir_.relsInfo.size(); ++relIdx) {
      if (relIdx == anchor_edge_pos_ || relIdx == shape.leftRel ||
          relIdx == shape.rightRel) {
        continue;
      }
      const auto& rel = pattern_ir_.relsInfo[relIdx];
      const bool connectsMessages =
          (rel.srcNodeIdx == shape.leftNode && rel.dstNodeIdx == shape.rightNode) ||
          (rel.srcNodeIdx == shape.rightNode && rel.dstNodeIdx == shape.leftNode);
      if (!connectsMessages || shape.middleRel != UINT32_MAX) {
        return std::nullopt;
      }
      shape.middleRel = relIdx;
    }
    if (shape.middleRel == UINT32_MAX) {
      return std::nullopt;
    }
    return shape;
  };

  auto shape = detectShape();
  if (!shape.has_value()) {
    VLOG(1) << "Existing target REL insert fast path rejected for "
            << target_name_ << ": unsupported residual shape";
    return false;
  }

  struct TraversalCacheKey {
    uint32_t relIdx;
    uint32_t fromPos;
    uint32_t toPos;
    label_t label;
    vid_t vid;
    bool operator==(const TraversalCacheKey& other) const {
      return relIdx == other.relIdx && fromPos == other.fromPos &&
             toPos == other.toPos && label == other.label && vid == other.vid;
    }
  };
  struct TraversalCacheHash {
    size_t operator()(const TraversalCacheKey& key) const noexcept {
      size_t seed = 0;
      auto mix = [&seed](uint64_t value) {
        seed ^= std::hash<uint64_t>{}(value) + 0x9e3779b97f4a7c15ULL +
                (seed << 6) + (seed >> 2);
      };
      mix(key.relIdx);
      mix(key.fromPos);
      mix(key.toPos);
      mix(key.label);
      mix(key.vid);
      return seed;
    }
  };
  using TraversalCache =
      std::unordered_map<TraversalCacheKey,
                         std::vector<std::pair<label_t, vid_t>>,
                         TraversalCacheHash>;

  auto labeledKey = [](label_t label, vid_t vid) -> uint64_t {
    return (static_cast<uint64_t>(label) << 32) | static_cast<uint64_t>(vid);
  };

  auto neighbors = [&](TraversalCache& traversalCache, uint32_t relIdx,
                       uint32_t fromPos, uint32_t toPos, label_t fromLabel,
                       vid_t fromVid)
      -> const std::vector<std::pair<label_t, vid_t>>& {
    static const std::vector<std::pair<label_t, vid_t>> kEmpty;
    if (relIdx >= pattern_ir_.relsInfo.size() ||
        toPos >= node_all_labels_.size()) {
      return kEmpty;
    }
    const auto& rel = pattern_ir_.relsInfo[relIdx];
    bool logicalForward = false;
    if (rel.srcNodeIdx == fromPos && rel.dstNodeIdx == toPos) {
      logicalForward = true;
    } else if (rel.dstNodeIdx == fromPos && rel.srcNodeIdx == toPos) {
      logicalForward = false;
    } else {
      return kEmpty;
    }
    TraversalCacheKey key{relIdx, fromPos, toPos, fromLabel, fromVid};
    auto found = traversalCache.find(key);
    if (found != traversalCache.end()) {
      return found->second;
    }
    // Keep one entry per physical neighbor. The join below multiplies the
    // three bags; a visited set would silently erase parallel witnesses.
    std::vector<std::pair<label_t, vid_t>> reached;
    const bool outgoing =
        logicalForward == (rel.edgeType == common::EdgeType::OUTGOING);
    for (const auto& [source, destination] :
         path_edges_[relIdx].physical_label_pairs) {
      const auto edge = path_edges_[relIdx].edge_label;
      if (outgoing && source == fromLabel) {
        auto adjacent =
            graph.GetGenericOutgoingGraphView(source, destination, edge, ts)
                .get_edges(fromVid);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
          reached.emplace_back(destination, it.get_vertex());
      }
      if (!outgoing && destination == fromLabel) {
        auto adjacent =
            graph.GetGenericIncomingGraphView(destination, source, edge, ts)
                .get_edges(fromVid);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
          reached.emplace_back(source, it.get_vertex());
      }
    }
    const auto& allowed = node_all_labels_[toPos];
    reached.erase(
        std::remove_if(reached.begin(), reached.end(), [&](const auto& row) {
          return std::find(allowed.begin(), allowed.end(), row.first) ==
                 allowed.end();
        }),
        reached.end());
    auto [it, _] = traversalCache.emplace(key, std::move(reached));
    return it->second;
  };

  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);

  struct PendingWrite {
    const EdgeChange* change;
    std::vector<Property> values;
  };
  std::vector<PendingWrite> pendingWrites;
  pendingWrites.reserve(sortedChanges.size());
  std::vector<std::vector<uint8_t>> pendingHasValue;
  pendingHasValue.reserve(sortedChanges.size());
  for (const auto& change : sortedChanges) {
    pendingWrites.push_back(
        PendingWrite{&change, std::vector<Property>(aggregate_columns_.size())});
    pendingHasValue.emplace_back(aggregate_columns_.size(), 0);
  }
  std::vector<Derivation> allDerivs;
  std::vector<size_t> derivWriteIndices;

  const auto& anchorRel = pattern_ir_.relsInfo[anchor_edge_pos_];
  const bool anchorIncoming =
      anchorRel.edgeType == common::EdgeType::INCOMING;
  const bool profile = FillMaintenanceProfileEnabled();
  const auto collectStart =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};
  uint64_t totalLeftNeighbors = 0;
  uint64_t totalRightNeighbors = 0;
  uint64_t totalMiddleNeighbors = 0;

  struct CollectStats {
    uint64_t leftNeighbors{0};
    uint64_t rightNeighbors{0};
    uint64_t middleNeighbors{0};
  };

  auto collectRange = [&](size_t begin, size_t end,
                          std::vector<Derivation>& outDerivs,
                          std::vector<size_t>& outIndices,
                          CollectStats& stats) {
    TraversalCache traversalCache;
    for (size_t changeIndex = begin; changeIndex < end; ++changeIndex) {
      const auto& change = sortedChanges[changeIndex];
      const auto& edge = change.identity;
      const vid_t anchorSrcVid = anchorIncoming ? edge.dst : edge.src;
      const vid_t anchorDstVid = anchorIncoming ? edge.src : edge.dst;
      const label_t anchorSrcLabel =
          anchorIncoming ? edge.dstLabel : edge.srcLabel;
      const label_t anchorDstLabel =
          anchorIncoming ? edge.srcLabel : edge.dstLabel;

      const auto& leftMessages =
          neighbors(traversalCache, shape->leftRel, anchor_src_pos_,
                    shape->leftNode, anchorSrcLabel, anchorSrcVid);
      const auto& rightMessages =
          neighbors(traversalCache, shape->rightRel, anchor_dst_pos_,
                    shape->rightNode, anchorDstLabel, anchorDstVid);
      if (profile) {
        stats.leftNeighbors += leftMessages.size();
        stats.rightNeighbors += rightMessages.size();
      }

      std::unordered_map<uint64_t, size_t> rightSet;
      rightSet.reserve(rightMessages.size());
      for (const auto& [label, vid] : rightMessages) {
        ++rightSet[labeledKey(label, vid)];
      }

      std::vector<Derivation> derivations;
      auto appendDerivation = [&](label_t leftLabel, vid_t leftVid,
                                  label_t rightLabel, vid_t rightVid) {
        Derivation deriv;
        deriv.nodeVids.assign(node_labels_.size(), kInvalidVid);
        deriv.nodeLabels.assign(node_labels_.size(),
                                std::numeric_limits<label_t>::max());
        deriv.nodeVids[anchor_src_pos_] = anchorSrcVid;
        deriv.nodeLabels[anchor_src_pos_] = anchorSrcLabel;
        deriv.nodeVids[anchor_dst_pos_] = anchorDstVid;
        deriv.nodeLabels[anchor_dst_pos_] = anchorDstLabel;
        deriv.nodeVids[shape->leftNode] = leftVid;
        deriv.nodeLabels[shape->leftNode] = leftLabel;
        deriv.nodeVids[shape->rightNode] = rightVid;
        deriv.nodeLabels[shape->rightNode] = rightLabel;
        derivations.push_back(std::move(deriv));
      };

      if (leftMessages.size() <= rightMessages.size()) {
        for (const auto& [leftLabel, leftVid] : leftMessages) {
          const auto& middleNeighbors =
              neighbors(traversalCache, shape->middleRel, shape->leftNode,
                        shape->rightNode, leftLabel, leftVid);
          if (profile) {
            stats.middleNeighbors += middleNeighbors.size();
          }
          for (const auto& [rightLabel, rightVid] : middleNeighbors) {
            if (rightSet.find(labeledKey(rightLabel, rightVid)) ==
                rightSet.end()) {
              continue;
            }
            for (size_t copy = 0; copy < rightSet.at(labeledKey(rightLabel, rightVid)); ++copy)
              appendDerivation(leftLabel, leftVid, rightLabel, rightVid);
          }
        }
      } else {
        std::unordered_map<uint64_t, size_t> leftSet;
        leftSet.reserve(leftMessages.size());
        for (const auto& [label, vid] : leftMessages) {
          ++leftSet[labeledKey(label, vid)];
        }
        for (const auto& [rightLabel, rightVid] : rightMessages) {
          const auto& middleNeighbors =
              neighbors(traversalCache, shape->middleRel, shape->rightNode,
                        shape->leftNode, rightLabel, rightVid);
          if (profile) {
            stats.middleNeighbors += middleNeighbors.size();
          }
          for (const auto& [leftLabel, leftVid] : middleNeighbors) {
            if (leftSet.find(labeledKey(leftLabel, leftVid)) == leftSet.end()) {
              continue;
            }
            for (size_t copy = 0; copy < leftSet.at(labeledKey(leftLabel, leftVid)); ++copy)
              appendDerivation(leftLabel, leftVid, rightLabel, rightVid);
          }
        }
      }

      // Each row represents a physical witness, including parallel edges.
      FilterDerivationsByPredicate(graph, ts, derivations);
      for (auto& deriv : derivations) {
        outIndices.push_back(changeIndex);
        outDerivs.push_back(std::move(deriv));
      }
    }
  };

  const size_t targetRowsPerWorker = 16;
  size_t workerCount = 1;
  if (sortedChanges.size() >= targetRowsPerWorker * 2 &&
      max_maintenance_workers_ > 1) {
    workerCount = std::min<size_t>(
        max_maintenance_workers_,
        (sortedChanges.size() + targetRowsPerWorker - 1) / targetRowsPerWorker);
  }

  if (workerCount == 1) {
    CollectStats stats;
    collectRange(0, sortedChanges.size(), allDerivs, derivWriteIndices, stats);
    totalLeftNeighbors = stats.leftNeighbors;
    totalRightNeighbors = stats.rightNeighbors;
    totalMiddleNeighbors = stats.middleNeighbors;
  } else {
    std::vector<std::vector<Derivation>> workerDerivs(workerCount);
    std::vector<std::vector<size_t>> workerIndices(workerCount);
    std::vector<CollectStats> workerStats(workerCount);
    std::atomic<bool> failed{false};
    std::mutex errorMutex;
    std::string firstError;
    std::vector<std::thread> workers;
    workers.reserve(workerCount);
    for (size_t worker = 0; worker < workerCount; ++worker) {
      const size_t begin = sortedChanges.size() * worker / workerCount;
      const size_t end = sortedChanges.size() * (worker + 1) / workerCount;
      workers.emplace_back([&, worker, begin, end]() {
        try {
          collectRange(begin, end, workerDerivs[worker], workerIndices[worker],
                       workerStats[worker]);
        } catch (const std::exception& e) {
          failed.store(true, std::memory_order_relaxed);
          std::lock_guard<std::mutex> guard(errorMutex);
          if (firstError.empty()) {
            firstError = e.what();
          }
        }
      });
    }
    for (auto& worker : workers) {
      worker.join();
    }
    if (failed.load(std::memory_order_relaxed)) {
      THROW_RUNTIME_ERROR("Existing target REL collection failed: " +
                          firstError);
    }
    for (size_t worker = 0; worker < workerCount; ++worker) {
      totalLeftNeighbors += workerStats[worker].leftNeighbors;
      totalRightNeighbors += workerStats[worker].rightNeighbors;
      totalMiddleNeighbors += workerStats[worker].middleNeighbors;
      derivWriteIndices.insert(derivWriteIndices.end(),
                               workerIndices[worker].begin(),
                               workerIndices[worker].end());
      allDerivs.insert(allDerivs.end(),
                       std::make_move_iterator(workerDerivs[worker].begin()),
                       std::make_move_iterator(workerDerivs[worker].end()));
    }
  }
  const auto collectEnd =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};

  std::vector<std::vector<Property>> batchContribs(aggregate_columns_.size());
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    if (ci < boundAsts.size() && boundAsts[ci] != nullptr) {
      batchContribs[ci] = EvalAstContributionsBatch(
          pattern_ir_, aggregate_columns_[ci], allDerivs, *boundAsts[ci]);
    }
  }

  for (size_t r = 0; r < allDerivs.size(); ++r) {
    const size_t writeIndex = derivWriteIndices[r];
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      Property contrib;
      if (!batchContribs[ci].empty()) {
        contrib = std::move(batchContribs[ci][r]);
      } else {
        contrib = ComputeContributionWithAst(graph, ts, col, allDerivs[r],
                                             &boundAsts, ci);
      }
      if (contrib.type() == DataTypeId::kEmpty) {
        continue;
      }
      auto& total = pendingWrites[writeIndex].values[ci];
      auto& hasValue = pendingHasValue[writeIndex][ci];
      total = hasValue ? TypedAdd(total, contrib, /*sign=*/+1, col.targetType,
                                 col.wrapsSignedArithmetic)
                       : TypedAdd(Property(), contrib, /*sign=*/+1,
                                  col.targetType, col.wrapsSignedArithmetic);
      hasValue = true;
    }
  }
  const auto aggregateEnd =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};

  for (size_t wi = 0; wi < pendingWrites.size(); ++wi) {
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      if (!pendingHasValue[wi][ci]) {
        pendingWrites[wi].values[ci] =
            get_default_value(aggregate_columns_[ci].targetType);
      }
    }
  }
  const auto writeStart =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};

  auto writeEmbedded = [&](const EdgeChange& change, int32_t propId,
                           const Property& value) -> bool {
    const auto& edge = change.identity;
    auto accessor =
        graph.GetEdgeDataAccessor(edge.srcLabel, edge.dstLabel, edge.edgeLabel,
                                  propId);
    auto findEdge = [&](const GenericView& view, vid_t owner, vid_t neighbor,
                        int32_t offset, NbrIterator& out) -> bool {
      auto edges = view.get_edges(owner);
      if (offset >= 0) {
        const auto* start = static_cast<const char*>(edges.start_ptr);
        const auto* end = static_cast<const char*>(edges.end_ptr);
        const auto byteOffset =
            static_cast<size_t>(offset) * static_cast<size_t>(edges.cfg.stride);
        if (start != nullptr) {
          const auto* ptr = start + byteOffset;
          if (ptr >= end) {
            return false;
          }
          NbrIterator it;
          it.init(ptr, end, edges.cfg, ts, start);
          if (it != edges.end() && it.get_offset() == offset &&
              it.get_vertex() == neighbor) {
            out = it;
            return true;
          }
        }
      }
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() == neighbor) {
          out = it;
          return true;
        }
      }
      return false;
    };

    bool wroteOutgoing = false;
    auto view = graph.GetGenericOutgoingGraphView(
        edge.srcLabel, edge.dstLabel, edge.edgeLabel, ts);
    NbrIterator outIt;
    if (findEdge(view, edge.src, edge.dst, edge.oeOffset, outIt)) {
      MeasureFillPhysicalWrite([&] {
        accessor.set_data(outIt, value, ts);
      });
      wroteOutgoing = true;
    }
    if (!wroteOutgoing) {
      VLOG(1) << "Existing target REL insert fast path could not locate "
                 "outgoing target edge for "
              << target_name_ << " edge_label="
              << static_cast<uint32_t>(edge.edgeLabel) << " src_label="
              << static_cast<uint32_t>(edge.srcLabel) << " dst_label="
              << static_cast<uint32_t>(edge.dstLabel) << " src=" << edge.src
              << " dst=" << edge.dst << " oe_offset=" << edge.oeOffset;
      return false;
    }

    bool wroteIncoming = false;
    auto incoming = graph.GetGenericIncomingGraphView(
        edge.dstLabel, edge.srcLabel, edge.edgeLabel, ts);
    NbrIterator inIt;
    if (findEdge(incoming, edge.dst, edge.src, edge.ieOffset, inIt)) {
      MeasureFillPhysicalWrite([&] {
        accessor.set_data(inIt, value, ts);
      });
      wroteIncoming = true;
    }
    if (!wroteIncoming) {
      VLOG(1) << "Existing target REL insert wrote outgoing edge only for "
              << target_name_ << " edge_label="
              << static_cast<uint32_t>(edge.edgeLabel);
    }
    return true;
  };

  for (const auto& write : pendingWrites) {
    const auto& edge = write.change->identity;
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (txn != nullptr) {
        const bool ok =
            edge.oeOffset >= 0
                ? txn->UpdateEdgeProperty(edge.srcLabel, edge.src,
                                          edge.dstLabel, edge.dst,
                                          edge.edgeLabel, edge.oeOffset,
                                          edge.ieOffset, col.targetPropId,
                                          write.values[ci])
                : txn->UpdateEdgeProperty(edge.srcLabel, edge.src,
                                          edge.dstLabel, edge.dst,
                                          edge.edgeLabel, col.targetPropId,
                                          write.values[ci]);
        if (!ok) {
          THROW_RUNTIME_ERROR(common::stringFormat(
              "Target REL recompute failed for {} column {}",
              target_name_, col.targetPropName));
        }
      } else if (!writeEmbedded(*write.change, col.targetPropId,
                                write.values[ci])) {
        THROW_RUNTIME_ERROR(common::stringFormat(
            "Target REL recompute could not locate target edge for {} column {}",
            target_name_, col.targetPropName));
      }
    }
  }

  if (profile) {
    const auto done = std::chrono::steady_clock::now();
    LOG(INFO) << "ExistingTargetRelProfile[" << target_name_
              << "] changes=" << sortedChanges.size()
              << " derivs=" << allDerivs.size()
              << " left_neighbors=" << totalLeftNeighbors
              << " right_neighbors=" << totalRightNeighbors
              << " middle_neighbors=" << totalMiddleNeighbors
              << " collect_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     collectEnd - collectStart)
                     .count()
              << " aggregate_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     aggregateEnd - collectEnd)
                     .count()
              << " write_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     done - writeStart)
                     .count();
  }

  return true;
}

void PatternMaterializedIndex::ApplyBatchDerivedDistinctCount(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn, Allocator* alloc) {
  std::unordered_set<vid_t> sources;
  for (size_t plan = 0; plan < traversal_plans_.size(); ++plan) {
    if (traversal_plans_[plan].edgeLabel != changes.front().identity.edgeLabel) continue;
    for (const auto& change : changes) {
      const auto& e = change.identity;
      const auto matches = CompleteAnchoredMatch(graph, ts, plan, e.src, e.dst,
                                                  e.srcLabel, e.dstLabel, &e);
      for (const auto& deriv : matches) sources.insert(deriv.nodeVids[anchor_src_pos_]);
    }
  }
  struct ResetMasks {
    decltype(recompute_excluded_edges_)& outgoing;
    decltype(recompute_excluded_incoming_)& incoming;
    ~ResetMasks() { outgoing.clear(); incoming.clear(); }
  } reset{recompute_excluded_edges_, recompute_excluded_incoming_};
  if (sign < 0) {
    for (const auto& change : changes) {
      auto e = change.identity;
      const auto outgoing = graph.GetGenericOutgoingGraphView(e.srcLabel, e.dstLabel, e.edgeLabel, ts);
      const auto incoming = graph.GetGenericIncomingGraphView(e.dstLabel, e.srcLabel, e.edgeLabel, ts);
      const auto adjacent = outgoing.get_edges(e.src);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        if (it.get_vertex() != e.dst || (e.oeOffset >= 0 && it.get_offset() != e.oeOffset)) continue;
        e.oeOffset = it.get_offset();
        recompute_excluded_edges_.insert(e);
        auto in = e;
        in.oeOffset = e.ieOffset >= 0 ? e.ieOffset : search_other_offset_with_cur_offset(
            outgoing, incoming, e.src, e.dst, it.get_offset(),
            graph.schema().get_edge_properties(e.srcLabel, e.dstLabel, e.edgeLabel));
        recompute_excluded_incoming_.insert(in);
      }
    }
  }
  RelDeltaMap deltas;
  const auto& col = aggregate_columns_.front();
  for (const auto source : sources) {
    std::unordered_map<vid_t, std::unordered_set<uint64_t>> witnesses;
    const auto matches = CompleteAnchoredMatchFromNode(graph, ts, anchor_src_pos_, source, anchor_src_label_);
    for (const auto& deriv : matches) {
      const auto p = *distinct_count_node_pos_;
      witnesses[deriv.nodeVids[anchor_dst_pos_]].insert(
          (uint64_t(deriv.nodeLabels[p]) << 32) | deriv.nodeVids[p]);
    }
    std::unordered_map<vid_t, int64_t> difference;
    for (const auto& [destination, values] : witnesses) difference[destination] = values.size();
    const auto existing = graph.GetGenericOutgoingGraphView(anchor_src_label_, anchor_dst_label_, anchor_edge_label_, ts);
    const auto values = graph.GetEdgeDataAccessor(anchor_src_label_, anchor_dst_label_, anchor_edge_label_, col.targetPropName);
    auto adjacent = existing.get_edges(source);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
      difference[it.get_vertex()] -= values.get_data(it).as_int64();
    for (const auto& [destination, delta] : difference) {
      if (delta)
        deltas[(uint64_t(source) << 32) | destination].emplace_back(
            col.targetPropName, Property::from_int64(delta), col.targetType);
    }
  }
  recompute_excluded_edges_.clear();
  recompute_excluded_incoming_.clear();
  ApplyMergedRelAggregateDeltas(graph, ts, deltas, +1, txn, alloc);
  if (fill_registry_) fill_registry_->RecordMaintenancePath(
      target_name_, "affected_anchor_recompute", changes.size(), sources.size());
}

void PatternMaterializedIndex::ApplyBatchRelAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign, UpdateTransaction* txn,
    Allocator* alloc) {
  if (!exists_predicates_.empty()) {
    ApplyExistentialAggregateDeltas(graph, ts, sortedChanges, sign, txn,
                                    txn ? &txn->getAllocator() : alloc);
    return;
  }
  if (sortedChanges.empty())
    return;
  if (distinct_count_node_pos_) {
    ApplyBatchDerivedDistinctCount(graph, ts, sortedChanges, sign, txn, alloc);
    return;
  }
  const auto& eventTable = sortedChanges.front().identity;
  const auto edge_label = eventTable.edgeLabel;
  // An existing carrier occurs only once in these sources. If every physical
  // carrier of the affected endpoint pairs is about to disappear, no stored
  // aggregate survives that could require a delta. Prove this by identity;
  // a partial deletion of parallel carriers must use normal maintenance.
  if (sign < 0 && IsExistingTargetRelTable(edge_label, eventTable.srcLabel, eventTable.dstLabel) &&
      std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
          [edge_label](const auto& plan) { return plan.edgeLabel == edge_label; }) == 1) {
    std::unordered_set<PhysicalEdgeIdentity, PhysicalEdgeIdentityHash> deleted;
    std::unordered_map<vid_t, std::unordered_set<vid_t>> affected;
    bool allPhysical = true;
    for (const auto& change : sortedChanges) {
      allPhysical = allPhysical && change.identity.oeOffset >= 0;
      deleted.insert(change.identity);
      affected[change.identity.src].insert(change.identity.dst);
    }
    const auto view = graph.GetGenericOutgoingGraphView(eventTable.srcLabel, eventTable.dstLabel, edge_label, ts);
    for (const auto& [source, destinations] : affected) {
      const auto adjacent = view.get_edges(source);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        if (destinations.contains(it.get_vertex()) && !deleted.contains(
              PhysicalEdgeIdentity{edge_label,eventTable.srcLabel,eventTable.dstLabel,source,it.get_vertex(),it.get_offset()}))
          allPhysical = false;
      }
    }
    if (allPhysical) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "target_edge_remove", sortedChanges.size(), 0);
      return;
    }
  }
  if (sign > 0 && IsExistingTargetRelTable(edge_label, eventTable.srcLabel,
                                            eventTable.dstLabel)) {
    // A MANY_MANY table is valid as an aggregate carrier while each concrete
    // endpoint pair is unique. Reject a newly introduced parallel carrier
    // even when no source witnesses currently produce a contribution.
    for (const auto& change : sortedChanges) {
      const auto& edge = change.identity;
      auto view = graph.GetGenericOutgoingGraphView(
          edge.srcLabel, edge.dstLabel, edge.edgeLabel, ts);
      auto edges = view.get_edges(edge.src);
      size_t carriers = 0;
      for (auto candidate = edges.begin(); candidate != edges.end(); ++candidate)
        if (candidate.get_vertex() == edge.dst) ++carriers;
      if (carriers > 1)
        THROW_RUNTIME_ERROR("Aggregate FILL requires a unique existing carrier per endpoint pair");
    }
    const auto occurrences = std::count_if(
        traversal_plans_.begin(), traversal_plans_.end(),
        [edge_label](const auto& plan) { return plan.edgeLabel == edge_label; });
    const bool hasFinalizer = std::any_of(aggregate_columns_.begin(),
        aggregate_columns_.end(), [](const auto& col) { return col.isFinalizer; });
    if (occurrences == 1 && !hasFinalizer &&
        TryApplyExistingTargetRelInsert(graph, ts, sortedChanges, txn)) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(
          target_name_, "target_edge_initialize", sortedChanges.size(), sortedChanges.size());
      return;
    }
  }
  const bool recursive_event =
      std::any_of(traversal_plans_.begin(), traversal_plans_.end(),
                  [&](const CompiledTraversalPlan& plan) {
                    return plan.edgeLabel == edge_label &&
                           pattern_ir_.relsInfo[plan.eventEdgeIdx].relType !=
                               common::QueryRelType::NON_RECURSIVE;
                  });
  bool anchored_event = false;
  if (anchored_runtime_ != nullptr) {
    for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
      if (traversal_plans_[planIdx].edgeLabel == edge_label &&
          planIdx < anchored_runtime_->occurrences.size() &&
          anchored_runtime_->occurrences[planIdx] != nullptr) {
        anchored_event = true;
        break;
      }
    }
  }
  // A property-free derived relation materializes DISTINCT endpoint pairs.
  // Its lifecycle path below performs direct edge writes and is deliberately
  // serial so the existence check and write remain ordered.
  if (anchor_edge_pos_ == UINT32_MAX && aggregate_columns_.empty()) {
    if (TryApplyUniqueWalkBatch(graph, ts, sortedChanges, sign, txn))
      return;
    if (TryApplySimpleTwoHopDerivedRelBatch(graph, ts, sortedChanges, sign,
                                            txn))
      return;
    ApplyBatchRelAggregateDeltasSerial(graph, ts, sortedChanges, sign, txn,
                                       alloc);
    return;
  }
  // Derived relations need a global derivation union and serial edge
  // lifecycle writeback. Their dedicated parallel path preserves both.
  if (row_count_column_.empty() && !anchored_event && anchor_edge_pos_ == UINT32_MAX &&
      sortedChanges.size() >= kParallelThreshold &&
      max_maintenance_workers_ > 1) {
    auto sortedEdges = EdgeChangeEndpoints(sortedChanges);
    ApplyBatchDerivedRelAggregateDeltasParallel(graph, ts, sortedEdges,
                                                edge_label, eventTable.srcLabel,
                                                eventTable.dstLabel, sign, txn,
                                                alloc);
  } else if (!row_count_column_.empty() || anchored_event || recursive_event ||
             sortedChanges.size() < kParallelThreshold ||
             max_maintenance_workers_ <= 1) {
    ApplyBatchRelAggregateDeltasSerial(graph, ts, sortedChanges, sign, txn,
                                       alloc);
  } else {
    auto sortedEdges = EdgeChangeEndpoints(sortedChanges);
    ApplyBatchRelAggregateDeltasParallel(graph, ts, sortedEdges, edge_label,
                                         eventTable.srcLabel,
                                         eventTable.dstLabel, sign, txn);
  }
}

void PatternMaterializedIndex::ApplyBatchRelAggregateDeltasSerial(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign, UpdateTransaction* txn,
    Allocator* alloc) {
  if (sortedChanges.empty())
    return;
  const auto edge_label = sortedChanges.front().identity.edgeLabel;
  LOG(INFO) << "RELSerialEnter[" << target_name_ << "] edge_label="
            << edge_label << " batch=" << sortedChanges.size();
  // REL FILL: key = (anchorSrc << 32) | anchorDst (combined 64-bit).
  // Map of combined key → list of (targetPropName, contribution, targetType).
  RelDeltaMap anchor_deltas;
  const bool is_property_free_derived_rel =
      anchor_edge_pos_ == UINT32_MAX && aggregate_columns_.empty();

  std::shared_ptr<const EdgeOwnershipMap> batchOwnership;
  const size_t matchingOccurrences =
      std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                    [edge_label](const auto& plan) {
                      return plan.edgeLabel == edge_label;
                    });
  if (matchingOccurrences > 1) {
    batchOwnership = BuildEdgeOwnershipMap(sortedChanges);
  }

  // Compute all ownership-filtered occurrences before any writeback. A
  // failure in one occurrence invalidates every partial result in this batch.
  std::vector<std::optional<std::vector<AggregatedTargetRow>>>
      preparedAggregates(traversal_plans_.size());
  bool allAggregated = batchOwnership != nullptr;
  if (batchOwnership) {
    for (size_t i = 0; i < traversal_plans_.size(); ++i) {
      if (traversal_plans_[i].edgeLabel != edge_label)
        continue;
      preparedAggregates[i] = MatchAnchoredBatchAggregatedWithPipeline(
          graph, ts, i, sortedChanges, batchOwnership);
      if (!preparedAggregates[i]) {
        allAggregated = false;
        break;
      }
    }
    VLOG(1) << "Repeated-occurrence batch " << target_name_
            << (allAggregated ? " aggregated" : " derivation fallback");
  }

  // Two derived COUNT columns can count the same mandatory match rows.
  // Keep their deltas as one integer per endpoint pair. The generic REL path
  // materializes two Properties and two named RelDeltas per key, then merges
  // them again before writing; on wide BI4 batches that intermediate work is
  // larger than the actual graph traversal. The physical schema and each
  // grouped row's equal contributions are checked before this path writes.
  bool compactPairedCount =
      txn != nullptr && anchor_edge_pos_ == UINT32_MAX &&
      anchor_label_pairs_.size() == 1 && aggregate_columns_.size() == 2 &&
      !row_count_column_.empty() &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& col) {
                    return col.funcType == AggregateFuncType::kCount &&
                           col.targetType == DataTypeId::kInt64 &&
                           !col.isFinalizer && !col.wrapsSignedArithmetic &&
                           !col.targetPropName.empty();
                  });
  if (compactPairedCount) {
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    const auto names = graph.schema().get_edge_property_names(
        srcLabel, dstLabel, anchor_edge_label_);
    compactPairedCount = names.size() == 2 &&
        aggregate_columns_[0].targetPropName !=
            aggregate_columns_[1].targetPropName &&
        (row_count_column_ == aggregate_columns_[0].targetPropName ||
         row_count_column_ == aggregate_columns_[1].targetPropName) &&
        std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                    [&](const auto& col) {
                      return std::find(names.begin(), names.end(),
                                       col.targetPropName) != names.end();
                    }) &&
        (fill_registry_ == nullptr ||
         fill_registry_->GetMaintainersCached(
             anchor_edge_label_, srcLabel, dstLabel).empty());
    for (const auto& name : names)
      if (graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                    name).is_bundled())
        compactPairedCount = false;
  }
  if (compactPairedCount) {
    const bool profileCompact = FillMaintenanceProfileEnabled();
    const auto compactStarted = profileCompact
        ? std::chrono::steady_clock::now()
        : std::chrono::steady_clock::time_point{};
    std::vector<std::optional<std::vector<AggregatedTargetRow>>> compactRows(
        traversal_plans_.size());
    bool complete = true;
    for (size_t i = 0; i < traversal_plans_.size(); ++i) {
      if (traversal_plans_[i].edgeLabel != edge_label)
        continue;
      compactRows[i] = batchOwnership
          ? (allAggregated ? std::move(preparedAggregates[i]) : std::nullopt)
          : MatchAnchoredBatchAggregatedWithPipeline(
                graph, ts, i, sortedChanges, nullptr);
      if (!compactRows[i]) {
        complete = false;
        break;
      }
    }
    if (complete) {
      const auto compactMatchDone = profileCompact
          ? std::chrono::steady_clock::now()
          : std::chrono::steady_clock::time_point{};
      std::vector<std::pair<uint64_t, int64_t>> orderedCounts;
      size_t estimated = 0;
      for (const auto& rows : compactRows)
        if (rows)
          estimated += rows->size();
      orderedCounts.reserve(estimated);
      bool keysSorted = true;
      for (const auto& rows : compactRows) {
        if (!rows)
          continue;
        for (const auto& row : *rows) {
          if (row.anchorSrc == kInvalidVid || row.anchorDst == kInvalidVid)
            continue;
          if (row.anchorSrcLabel != anchor_label_pairs_.front().first ||
              row.anchorDstLabel != anchor_label_pairs_.front().second ||
              row.columnContribs.size() != 2 ||
              row.columnContribs[0].type() != DataTypeId::kInt64 ||
              row.columnContribs[1].type() != DataTypeId::kInt64 ||
              row.columnContribs[0].as_int64() < 0 ||
              row.columnContribs[0].as_int64() !=
                  row.columnContribs[1].as_int64()) {
            complete = false;
            break;
          }
          const uint64_t key = (uint64_t(row.anchorSrc) << 32) | row.anchorDst;
          if (!orderedCounts.empty() && orderedCounts.back().first > key)
            keysSorted = false;
          orderedCounts.emplace_back(key, row.columnContribs[0].as_int64());
        }
        if (!complete)
          break;
      }
      if (complete) {
        if (!keysSorted)
          std::sort(orderedCounts.begin(), orderedCounts.end(),
                    [](const auto& lhs, const auto& rhs) {
                      return lhs.first < rhs.first;
                    });
        size_t unique = 0;
        for (size_t i = 0; i < orderedCounts.size(); ++i) {
          const auto [key, value] = orderedCounts[i];
          if (unique && orderedCounts[unique - 1].first == key) {
            auto& count = orderedCounts[unique - 1].second;
            if (__builtin_add_overflow(count, value, &count))
              THROW_RUNTIME_ERROR("Integer overflow in paired COUNT maintenance");
          } else {
            orderedCounts[unique++] = {key, value};
          }
        }
        orderedCounts.resize(unique);
        const auto compactMapDone = profileCompact
            ? std::chrono::steady_clock::now()
            : std::chrono::steady_clock::time_point{};
        const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
        const auto names = graph.schema().get_edge_property_names(
            srcLabel, dstLabel, anchor_edge_label_);
        const auto edgeSchema = graph.schema().get_edge_schema(
            srcLabel, dstLabel, anchor_edge_label_);
        const size_t rowCountIndex = names[0] == row_count_column_ ? 0 : 1;
        int32_t propertyIds[2];
        const AggregateColumnInfo* columns[2] = {nullptr, nullptr};
        for (size_t property = 0; property < 2; ++property) {
          propertyIds[property] = edgeSchema->get_property_index(names[property]);
          for (const auto& col : aggregate_columns_)
            if (col.targetPropName == names[property])
              columns[property] = &col;
          if (propertyIds[property] < 0 || columns[property] == nullptr)
            THROW_RUNTIME_ERROR("Invalid paired COUNT property schema");
        }
        const EdgeDataAccessor accessors[2] = {
            graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                      propertyIds[0]),
            graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                      propertyIds[1])};
        std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates[2];
        std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> adds;
        std::vector<std::tuple<vid_t, vid_t>> deletes;
        // The match scan above saw each source's whole outgoing list at this
        // timestamp: batch rows are non-parallel pairs (parallel ones take the
        // scalar path), so their WAL occurrence ordinals are zero.
        bool parallelDelete = false;
        for (size_t property = 0; property < 2; ++property)
          updates[property].reserve(orderedCounts.size());
        struct CompactWorkerRows {
          std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates[2];
          std::vector<std::tuple<vid_t, vid_t, int32_t, size_t, Property>>
              parallelUpdates;
          std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> adds;
          std::vector<std::tuple<vid_t, vid_t>> deletes;
          bool parallelDelete = false;
        };
        const size_t workerCount = std::min<size_t>(
            {std::max<size_t>(1, max_maintenance_workers_), size_t{16},
             std::max<size_t>(1, orderedCounts.size() / 8192)});
        std::vector<size_t> boundaries(workerCount + 1);
        boundaries.front() = 0;
        boundaries.back() = orderedCounts.size();
        for (size_t worker = 1; worker < workerCount; ++worker) {
          size_t boundary = orderedCounts.size() * worker / workerCount;
          while (boundary < orderedCounts.size() && boundary != 0 &&
                 (orderedCounts[boundary].first >> 32) ==
                     (orderedCounts[boundary - 1].first >> 32))
            ++boundary;
          boundaries[worker] = boundary;
        }
        std::vector<CompactWorkerRows> partials(workerCount);
        std::vector<std::exception_ptr> errors(workerCount);
        auto process = [&](size_t worker) {
          try {
            auto& out = partials[worker];
            const auto view = graph.GetGenericOutgoingGraphView(
                srcLabel, dstLabel, anchor_edge_label_, ts);
            vid_t cachedSrc = kInvalidVid;
            phmap::flat_hash_map<vid_t, NbrIterator> adjacent;
            phmap::flat_hash_set<vid_t> parallelDestinations;
            for (size_t i = boundaries[worker]; i < boundaries[worker + 1]; ++i) {
              const auto [key, magnitude] = orderedCounts[i];
              const vid_t src = static_cast<vid_t>(key >> 32);
              const vid_t dst = static_cast<vid_t>(key & 0xFFFFFFFF);
              int64_t signedDelta;
              if (__builtin_mul_overflow(magnitude, sign, &signedDelta))
                THROW_RUNTIME_ERROR("Integer overflow in paired signed COUNT delta");
              const Property delta = Property::from_int64(signedDelta);
              NbrIterator matched;
              if (src != cachedSrc) {
                cachedSrc = src;
                adjacent.clear();
                parallelDestinations.clear();
                const auto edges = view.get_edges(src);
                for (auto it = edges.begin(); it != edges.end(); ++it) {
                  const vid_t neighbor = it.get_vertex();
                  if (!adjacent.emplace(neighbor, it).second)
                    parallelDestinations.insert(neighbor);
                }
              }
              const auto foundEdge = adjacent.find(dst);
              const bool found = foundEdge != adjacent.end();
              const bool parallel = parallelDestinations.contains(dst);
              if (found)
                matched = foundEdge->second;
              if (!found) {
                if (signedDelta == 0)
                  continue;
                if (signedDelta < 0)
                  THROW_RUNTIME_ERROR(
                      "FILL row-count underflow for missing derived aggregate group");
                ValidateStoredAggregateCount(target_name_, *columns[0], Property(),
                                             delta, +1, delta, src, dst);
                ValidateStoredAggregateCount(target_name_, *columns[1], Property(),
                                             delta, +1, delta, src, dst);
                out.adds.emplace_back(src, dst,
                                      std::vector<Property>{delta, delta});
                continue;
              }
              const auto priorRows = accessors[rowCountIndex].get_data(matched);
              const bool startsNewGroup = signedDelta > 0 &&
                  (priorRows.type() == DataTypeId::kEmpty ||
                   IsNumericZero(priorRows));
              Property next[2];
              for (size_t property = 0; property < 2; ++property) {
                next[property] = TypedAdd(
                    startsNewGroup ? Property() :
                        accessors[property].get_data(matched),
                    delta, +1, DataTypeId::kInt64,
                    columns[property]->wrapsSignedArithmetic);
                ValidateStoredAggregateCount(
                    target_name_, *columns[property],
                    startsNewGroup ? Property() : accessors[property].get_data(matched),
                    delta, +1, next[property], src, dst);
              }
              if (next[rowCountIndex].as_int64() < 0)
                THROW_RUNTIME_ERROR(
                    "FILL row-count underflow in derived aggregate group");
              if (IsNumericZero(next[rowCountIndex])) {
                out.deletes.emplace_back(src, dst);
                out.parallelDelete |= parallel;
                continue;
              }
              for (size_t property = 0; property < 2; ++property) {
                if (parallel)
                  out.parallelUpdates.emplace_back(
                      src, dst, matched.get_offset(), property, next[property]);
                else
                  out.updates[property].emplace_back(
                      src, dst, matched.get_offset(), next[property]);
              }
            }
          } catch (...) { errors[worker] = std::current_exception(); }
        };
        std::vector<std::thread> threads;
        threads.reserve(workerCount - 1);
        for (size_t worker = 1; worker < workerCount; ++worker)
          threads.emplace_back(process, worker);
        process(0);
        for (auto& thread : threads)
          thread.join();
        for (const auto& error : errors)
          if (error)
            std::rethrow_exception(error);
        std::vector<std::tuple<vid_t, vid_t, int32_t, size_t, Property>>
            parallelUpdates;
        for (auto& partial : partials) {
          for (size_t property = 0; property < 2; ++property)
            updates[property].insert(updates[property].end(),
                std::make_move_iterator(partial.updates[property].begin()),
                std::make_move_iterator(partial.updates[property].end()));
          parallelUpdates.insert(parallelUpdates.end(),
              std::make_move_iterator(partial.parallelUpdates.begin()),
              std::make_move_iterator(partial.parallelUpdates.end()));
          adds.insert(adds.end(), std::make_move_iterator(partial.adds.begin()),
                      std::make_move_iterator(partial.adds.end()));
          deletes.insert(deletes.end(),
                         std::make_move_iterator(partial.deletes.begin()),
                         std::make_move_iterator(partial.deletes.end()));
          parallelDelete |= partial.parallelDelete;
        }
        for (const auto& [src, dst, offset, property, value] : parallelUpdates)
          if (!txn->UpdateEdgeProperty(srcLabel, src, dstLabel, dst,
                  anchor_edge_label_, offset, -1, propertyIds[property], value))
            THROW_RUNTIME_ERROR("Transactional FILL edge property write failed");
        for (size_t property = 0; property < 2; ++property)
          if (!updates[property].empty() &&
              !txn->UpdateEdgePropertyBatch(
                  srcLabel, dstLabel, anchor_edge_label_, propertyIds[property],
                  updates[property], max_maintenance_workers_,
                  /*unique_endpoint_pairs=*/true))
            THROW_RUNTIME_ERROR("Transactional FILL batch edge property write failed");
        const auto compactWriteDone = profileCompact
            ? std::chrono::steady_clock::now()
            : std::chrono::steady_clock::time_point{};
        const size_t deleteCount = deletes.size();
        const size_t addCount = adds.size();
        if (!deletes.empty()) {
          auto status = txn->BatchDeleteEdges(
              srcLabel, dstLabel, anchor_edge_label_, deletes,
              /*all_parallel=*/false,
              /*unique_endpoint_pairs=*/!parallelDelete);
          if (!status.ok())
            THROW_RUNTIME_ERROR("Deleting paired derived COUNT edges failed: " +
                                status.ToString());
        }
        if (!adds.empty()) {
          auto status = txn->BatchAddEdges(
              srcLabel, dstLabel, anchor_edge_label_, adds);
          if (!status.ok())
            THROW_RUNTIME_ERROR("Creating paired derived COUNT edges failed: " +
                                status.ToString());
        }
        if (profileCompact)
          LOG(INFO) << "RelCompactCountProfile target=" << target_name_
                    << " rows=" << orderedCounts.size()
                    << " deletes=" << deleteCount << " adds=" << addCount
                    << " match_ns="
                    << std::chrono::duration_cast<std::chrono::nanoseconds>(
                           compactMatchDone - compactStarted).count()
                    << " map_ns="
                    << std::chrono::duration_cast<std::chrono::nanoseconds>(
                           compactMapDone - compactMatchDone).count()
                    << " property_ns="
                    << std::chrono::duration_cast<std::chrono::nanoseconds>(
                           compactWriteDone - compactMapDone).count()
                    << " lifecycle_ns="
                    << std::chrono::duration_cast<std::chrono::nanoseconds>(
                           std::chrono::steady_clock::now() - compactWriteDone)
                           .count();
        return;
      }
    }
    // A non-COUNT contribution or unsupported matcher falls back to the
    // general path, which retains its own derivation and writeback behavior.
    if (batchOwnership)
      for (size_t i = 0; i < compactRows.size(); ++i)
        if (compactRows[i])
          preparedAggregates[i] = std::move(compactRows[i]);
  }

  // Phase 1: collect derivations, bulk-evaluate each AST column over the
  // whole batch (multi-row Context), then accumulate per anchor edge.
  const bool profile = FillMaintenanceProfileEnabled();
  const auto t_start =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};
  int64_t pipelineNs = 0;
  std::vector<Derivation> allDerivs;
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& plan = traversal_plans_[planIdx];
    if (plan.edgeLabel != edge_label)
      continue;
    const auto p_start =
        profile ? std::chrono::steady_clock::now()
                : std::chrono::steady_clock::time_point{};
    auto aggregatedRows =
        batchOwnership ? (allAggregated ? std::move(preparedAggregates[planIdx])
                                        : std::nullopt)
                       : MatchAnchoredBatchAggregatedWithPipeline(
                             graph, ts, planIdx, sortedChanges, nullptr);
    if (aggregatedRows.has_value()) {
      if (batchOwnership && fill_registry_)
        fill_registry_->RecordMaintenancePath(target_name_, "anchored_aggregate",
                                               sortedChanges.size(), aggregatedRows->size());
      if (aggregatedRows->size() <=
          std::numeric_limits<size_t>::max() - anchor_deltas.size()) {
        anchor_deltas.reserve(anchor_deltas.size() + aggregatedRows->size());
      }
      // The pipeline already grouped by target key; only the writeback map
      // needs feeding. Repeated-label variants performed canonical ownership
      // filtering before their partial GroupBy, so no cross-plan dedup remains
      // for this result either.
      for (auto& row : *aggregatedRows) {
        if (row.anchorSrc == kInvalidVid || row.anchorDst == kInvalidVid)
          continue;
        const uint64_t key =
            (static_cast<uint64_t>(row.anchorSrc) << 32) |
            static_cast<uint64_t>(row.anchorDst);
        std::vector<RelDelta>* keyDeltas = nullptr;
        for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
          const auto& col = aggregate_columns_[ci];
          if (col.targetPropName.empty())
            continue;
          const auto& contrib = row.columnContribs[ci];
          if (contrib.type() == DataTypeId::kEmpty)
            continue;
          if (keyDeltas == nullptr) {
            keyDeltas = &anchor_deltas[key];
            if (keyDeltas->empty() && aggregate_columns_.size() <= 4)
              keyDeltas->reserve(aggregate_columns_.size());
          }
          keyDeltas->emplace_back(col.targetPropName, contrib,
                                  col.targetType);
        }
      }
      continue;
    }
    auto pipelineDerivations = MatchAnchoredBatchWithPipeline(
        graph, ts, planIdx, sortedChanges);
    if (pipelineDerivations.has_value()) {
      if (fill_registry_) fill_registry_->RecordMaintenancePath(
          target_name_, "anchored_derivation", sortedChanges.size(), pipelineDerivations->size());
      if (profile) {
        pipelineNs +=
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - p_start)
                .count();
      }
      for (auto& deriv : *pipelineDerivations) {
        if (deriv.nodeVids[anchor_src_pos_] != kInvalidVid &&
            deriv.nodeVids[anchor_dst_pos_] != kInvalidVid) {
          allDerivs.push_back(std::move(deriv));
        }
      }
      continue;
    }
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "legacy", sortedChanges.size(), 0);
    for (const auto& change : sortedChanges) {
      const auto& edge = change.identity;
      auto derivations = CompleteAnchoredMatch(
          graph, ts, planIdx, edge.src, edge.dst, edge.srcLabel,
          edge.dstLabel, &edge);
      for (auto& deriv : derivations) {
        vid_t anchorSrc = deriv.nodeVids[anchor_src_pos_];
        vid_t anchorDst = deriv.nodeVids[anchor_dst_pos_];
        if (anchorSrc == kInvalidVid || anchorDst == kInvalidVid)
          continue;

        allDerivs.push_back(std::move(deriv));
      }
    }
  }
  if (allDerivs.empty() && anchor_deltas.empty())
    return;
  deduplicateDerivations(allDerivs);

  // Anchored event pipelines can omit predicates on the supplied event edge:
  // its properties arrive through MaintenanceEventInput rather than a graph
  // scan. Recheck the complete FILL predicate before changing a property-free
  // derived relation, including for DELETE while the old edge is still live.
  if (is_property_free_derived_rel &&
      (predicate_expr_ != nullptr || !exists_predicates_.empty())) {
    FilterDerivationsByPredicate(graph, ts, allDerivs);
  }

  if (is_property_free_derived_rel) {
    // A logical derived relation can own several physical edge tables (for
    // example ROOT_FORUM has COMMENT->FORUM and POST->FORUM children).  The
    // catalog entry which created this maintainer identifies only one child,
    // so anchor_src_label_/anchor_dst_label_ cannot be used as a global
    // write target.  Preserve the concrete labels discovered by traversal and
    // apply each endpoint pair to its matching physical table.
    using LabelPair = std::pair<label_t, label_t>;
    std::map<LabelPair, std::vector<std::pair<vid_t, vid_t>>>
        endpoints_by_label;
    for (const auto& deriv : allDerivs) {
      const label_t actual_src_label = deriv.nodeLabels[anchor_src_pos_];
      const label_t actual_dst_label = deriv.nodeLabels[anchor_dst_pos_];
      if (!graph.schema().has_edge_label(actual_src_label, actual_dst_label,
                                         anchor_edge_label_)) {
        THROW_RUNTIME_ERROR(
            "Property-free derived REL has no physical target table for " +
            std::to_string(actual_src_label) + "->" +
            std::to_string(actual_dst_label));
      }
      endpoints_by_label[{actual_src_label, actual_dst_label}].emplace_back(
          deriv.nodeVids[anchor_src_pos_], deriv.nodeVids[anchor_dst_pos_]);
    }
    if (endpoints_by_label.empty()) {
      return;
    }

    for (auto& [label_pair, endpoints] : endpoints_by_label) {
      const auto [actual_src_label, actual_dst_label] = label_pair;
      std::sort(endpoints.begin(), endpoints.end());
      endpoints.erase(std::unique(endpoints.begin(), endpoints.end()),
                      endpoints.end());

      if (sign > 0) {
        std::vector<std::pair<vid_t, vid_t>> missing;
        missing.reserve(endpoints.size());
        auto view = graph.GetGenericOutgoingGraphView(
            actual_src_label, actual_dst_label, anchor_edge_label_, ts);
        for (const auto& [anchorSrc, anchorDst] : endpoints) {
          bool found = false;
          for (auto it = view.get_edges(anchorSrc).begin();
               it != view.get_edges(anchorSrc).end(); ++it) {
            if (*it == anchorDst) {
              found = true;
              break;
            }
          }
          if (!found) {
            missing.emplace_back(anchorSrc, anchorDst);
          }
        }
        if (missing.empty()) {
          continue;
        }
        if (txn != nullptr) {
          auto status = txn->BatchAddEdges(actual_src_label, actual_dst_label,
                                           anchor_edge_label_, missing);
          if (!status.ok()) {
            THROW_RUNTIME_ERROR("Property-free derived REL insert failed: " +
                                status.ToString());
          }
        } else {
          if (alloc == nullptr) {
            THROW_RUNTIME_ERROR(
                "Property-free derived REL insert requires an allocator");
          }
          std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>
              additions;
          additions.reserve(missing.size());
          for (const auto& [anchorSrc, anchorDst] : missing) {
            additions.emplace_back(anchorSrc, anchorDst,
                                   std::vector<Property>{});
          }
          if (fill_registry_ != nullptr) {
            fill_registry_->CascadeBatchAddEdges(
                graph, ts, actual_src_label, actual_dst_label,
                anchor_edge_label_, additions, *alloc);
          } else {
            graph.BatchAddEdges(actual_src_label, actual_dst_label,
                                anchor_edge_label_, additions, ts, *alloc);
          }
        }
      } else {
        std::vector<std::tuple<vid_t, vid_t>> deletions;
        deletions.reserve(endpoints.size());
        const bool fixedHop = std::all_of(pattern_ir_.relsInfo.begin(),
            pattern_ir_.relsInfo.end(), [](const auto& rel) {
              return rel.relType == common::QueryRelType::NON_RECURSIVE;
            });
        std::unordered_set<PhysicalEdgeIdentity, PhysicalEdgeIdentityHash>
            deletedEdges;
        if (fixedHop) {
          deletedEdges.reserve(sortedChanges.size());
          for (const auto& change : sortedChanges)
            deletedEdges.insert(change.identity);
        }
        // The binder proved a plain directed two-hop source. Check its
        // physical catalog shape before using CSR offsets to distinguish
        // parallel witnesses with the same endpoint IDs.
        label_t personLabel = std::numeric_limits<label_t>::max();
        label_t middleLabel = std::numeric_limits<label_t>::max();
        label_t destinationLabel = std::numeric_limits<label_t>::max();
        const bool labelsReady = simple_two_hop_derived_rel_source_ &&
            pattern_ir_.relsInfo.size() == 2 && node_all_labels_.size() == 3 &&
            anchor_src_pos_ < 3 && anchor_dst_pos_ < 3 &&
            pattern_ir_.relsInfo[0].dstNodeIdx < 3 &&
            node_all_labels_[anchor_src_pos_].size() == 1 &&
            node_all_labels_[anchor_dst_pos_].size() == 1 &&
            node_all_labels_[pattern_ir_.relsInfo[0].dstNodeIdx].size() == 1;
        if (labelsReady) {
          personLabel = node_all_labels_[anchor_src_pos_].front();
          middleLabel =
              node_all_labels_[pattern_ir_.relsInfo[0].dstNodeIdx].front();
          destinationLabel = node_all_labels_[anchor_dst_pos_].front();
        }
        const bool directTwoHop = fixedHop &&
            labelsReady && !predicate_expr_ &&
            std::all_of(sortedChanges.begin(), sortedChanges.end(),
                        [](const auto& change) {
                          return change.identity.oeOffset >= 0;
                        }) &&
            row_count_column_.empty() && path_edges_.size() == 2 &&
            pattern_ir_.nodesInfo.size() == 3 &&
            pattern_ir_.relsInfo.size() == 2 &&
            node_all_labels_.size() == 3 &&
            actual_src_label == personLabel &&
            actual_dst_label == destinationLabel &&
            anchor_src_pos_ == pattern_ir_.relsInfo[0].srcNodeIdx &&
            pattern_ir_.relsInfo[0].dstNodeIdx ==
                pattern_ir_.relsInfo[1].srcNodeIdx &&
            anchor_dst_pos_ == pattern_ir_.relsInfo[1].dstNodeIdx &&
            anchor_src_pos_ != anchor_dst_pos_ &&
            anchor_src_pos_ != pattern_ir_.relsInfo[0].dstNodeIdx &&
            anchor_dst_pos_ != pattern_ir_.relsInfo[0].dstNodeIdx &&
            node_all_labels_[anchor_src_pos_] == std::vector<label_t>{personLabel} &&
            node_all_labels_[pattern_ir_.relsInfo[0].dstNodeIdx] ==
                std::vector<label_t>{middleLabel} &&
            node_all_labels_[anchor_dst_pos_] ==
                std::vector<label_t>{destinationLabel} &&
            pattern_ir_.relsInfo[0].edgeType == common::EdgeType::OUTGOING &&
            pattern_ir_.relsInfo[1].edgeType == common::EdgeType::OUTGOING &&
            path_edges_[0].is_outgoing && path_edges_[1].is_outgoing &&
            path_edges_[0].edge_label != path_edges_[1].edge_label &&
            path_edges_[0].edge_labels ==
                std::vector<label_t>{path_edges_[0].edge_label} &&
            path_edges_[1].edge_labels ==
                std::vector<label_t>{path_edges_[1].edge_label} &&
            path_edges_[0].physical_label_pairs ==
                std::vector<std::pair<label_t, label_t>>{{personLabel, middleLabel}} &&
            path_edges_[1].physical_label_pairs ==
                std::vector<std::pair<label_t, label_t>>{{middleLabel, destinationLabel}};
        std::optional<GenericView> locatedView;
        std::optional<GenericView> partOfView;
        if (directTwoHop) {
          locatedView.emplace(graph.GetGenericOutgoingGraphView(
              personLabel, middleLabel, path_edges_[0].edge_label, ts));
          partOfView.emplace(graph.GetGenericOutgoingGraphView(
              middleLabel, destinationLabel, path_edges_[1].edge_label, ts));
        }
        for (const auto& [anchorSrc, anchorDst] : endpoints) {
          bool survives = false;
          if (directTwoHop) {
            const auto cities = locatedView->get_edges(anchorSrc);
            for (auto cityEdge = cities.begin(); cityEdge != cities.end() &&
                                                 !survives; ++cityEdge) {
              const vid_t city = cityEdge.get_vertex();
              if (deletedEdges.contains(PhysicalEdgeIdentity{
                      path_edges_[0].edge_label, personLabel, middleLabel,
                      anchorSrc, city, cityEdge.get_offset()})) continue;
              const auto countries = partOfView->get_edges(city);
              for (auto countryEdge = countries.begin();
                   countryEdge != countries.end(); ++countryEdge) {
                if (countryEdge.get_vertex() != anchorDst) continue;
                if (!deletedEdges.contains(PhysicalEdgeIdentity{
                        path_edges_[1].edge_label, middleLabel, destinationLabel,
                        city, anchorDst, countryEdge.get_offset()})) {
                  survives = true;
                  break;
                }
              }
            }
          } else if (fixedHop) {
            // DELETE runs against the old graph. Keep an endpoint pair if
            // any complete witness avoids every physical edge in this batch.
            const auto candidates = CompleteAnchoredMatchFromNode(
                graph, ts, anchor_src_pos_, anchorSrc, actual_src_label);
            for (const auto& candidate : candidates) {
              if (candidate.nodeVids[anchor_dst_pos_] != anchorDst ||
                  candidate.nodeLabels[anchor_dst_pos_] != actual_dst_label)
                continue;
              const bool removed = std::any_of(
                  candidate.relationIdentities.begin(),
                  candidate.relationIdentities.end(),
                  [&](const auto& identity) {
                    return deletedEdges.contains(identity);
                  });
              if (!removed) { survives = true; break; }
            }
          }
          if (!survives) deletions.emplace_back(anchorSrc, anchorDst);
        }
        if (deletions.empty()) continue;
        if (txn != nullptr) {
          auto status = txn->BatchDeleteEdges(
              actual_src_label, actual_dst_label, anchor_edge_label_,
              deletions);
          if (!status.ok()) {
            THROW_RUNTIME_ERROR("Property-free derived REL delete failed: " +
                                status.ToString());
          }
        } else if (fill_registry_ != nullptr) {
          fill_registry_->CascadeBatchDeleteEdges(
              graph, ts, actual_src_label, actual_dst_label,
              anchor_edge_label_, deletions, alloc);
        } else {
          auto status = graph.BatchDeleteEdges(
              actual_src_label, actual_dst_label, anchor_edge_label_,
              deletions);
          if (!status.ok()) {
            THROW_RUNTIME_ERROR("Property-free derived REL delete failed: " +
                                status.ToString());
          }
        }
      }
    }
    return;
  }

  if (profile && !allDerivs.empty()) {
    LOG(INFO) << "FillMaintenanceProfile[" << target_name_
              << "] REL derive count=" << allDerivs.size()
              << " pipeline_ns=" << pipelineNs
              << " collect_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     std::chrono::steady_clock::now() - t_start)
                     .count();
  }
  std::vector<uint64_t> anchorKeys;
  anchorKeys.reserve(allDerivs.size());
  for (const auto& deriv : allDerivs) {
    const vid_t anchorSrc = deriv.nodeVids[anchor_src_pos_];
    const vid_t anchorDst = deriv.nodeVids[anchor_dst_pos_];
    anchorKeys.push_back((static_cast<uint64_t>(anchorSrc) << 32) |
                         static_cast<uint64_t>(anchorDst));
  }

  std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
  BindAstColumns(graph, ts, boundAsts);

  std::vector<std::vector<Property>> batchContribs(aggregate_columns_.size());
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    if (boundAsts[ci] == nullptr)
      continue;
    batchContribs[ci] = EvalAstContributionsBatch(
        pattern_ir_, aggregate_columns_[ci], allDerivs, *boundAsts[ci]);
  }

  for (size_t r = 0; r < allDerivs.size(); ++r) {
    uint64_t key = anchorKeys[r];
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      if (col.targetPropName.empty())
        continue;
      Property contrib;
      if (boundAsts[ci] != nullptr) {
        contrib = std::move(batchContribs[ci][r]);
      } else {
        contrib = ComputeContribution(graph, ts, col, allDerivs[r]);
      }
      if (contrib.type() == DataTypeId::kEmpty)
        continue;
      anchor_deltas[key].emplace_back(col.targetPropName, std::move(contrib),
                                      col.targetType);
    }
  }

  ApplyMergedRelAggregateDeltas(graph, ts, anchor_deltas, sign, txn, alloc);
}

void PatternMaterializedIndex::ApplyMergedRelAggregateDeltas(
    PropertyGraph& graph, timestamp_t ts, RelDeltaMap& anchor_deltas,
    int64_t sign, UpdateTransaction* txn, Allocator* alloc) {
  const bool batchProfile = FillMaintenanceProfileEnabled();
  const auto batchStarted = batchProfile
      ? std::chrono::steady_clock::now()
      : std::chrono::steady_clock::time_point{};
  std::vector<std::unique_ptr<execution::BindedExprBase>> finalizers;
  BindFinalizers(graph, ts, finalizers);
  bool skipIncomingOffset = anchor_label_pairs_.size() == 1;
  if (skipIncomingOffset) {
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    const auto propertyNames = graph.schema().get_edge_property_names(
        srcLabel, dstLabel, anchor_edge_label_);
    for (const auto& name : propertyNames) {
      if (graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                    name).is_bundled()) {
        skipIncomingOffset = false;
        break;
      }
    }
  }
  // Stage independent COUNT values before writing. The transaction's batch
  // writer validates physical offsets and records Undo/WAL for every row.
  bool batchCountWrites = txn != nullptr && skipIncomingOffset &&
                          anchor_edge_pos_ == UINT32_MAX &&
                          !row_count_column_.empty() &&
                          aggregate_columns_.size() == 2;
  std::vector<std::string> batchPropertyNames;
  int32_t batchPropertyIds[2] = {-1, -1};
  const AggregateColumnInfo* batchColumns[2] = {nullptr, nullptr};
  std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> batchUpdates[2];
  if (batchCountWrites) {
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    const auto edgeSchema = graph.schema().get_edge_schema(
        srcLabel, dstLabel, anchor_edge_label_);
    batchPropertyNames = graph.schema().get_edge_property_names(
        srcLabel, dstLabel, anchor_edge_label_);
    batchCountWrites = batchPropertyNames.size() == 2 &&
        aggregate_columns_[0].targetPropName !=
            aggregate_columns_[1].targetPropName &&
        (row_count_column_ == aggregate_columns_[0].targetPropName ||
         row_count_column_ == aggregate_columns_[1].targetPropName) &&
        std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                    [&](const auto& col) {
          return col.funcType == AggregateFuncType::kCount &&
                 col.targetType == DataTypeId::kInt64 && !col.isFinalizer &&
                 std::find(batchPropertyNames.begin(), batchPropertyNames.end(),
                           col.targetPropName) != batchPropertyNames.end();
        }) &&
        (fill_registry_ == nullptr ||
         fill_registry_->GetMaintainersCached(
             anchor_edge_label_, srcLabel, dstLabel).empty());
    if (batchCountWrites) {
      for (size_t property = 0; property < 2; ++property) {
        batchPropertyIds[property] = edgeSchema->get_property_index(
            batchPropertyNames[property]);
        for (const auto& col : aggregate_columns_)
          if (col.targetPropName == batchPropertyNames[property])
            batchColumns[property] = &col;
        if (batchPropertyIds[property] < 0) {
          batchCountWrites = false;
          break;
        }
        batchUpdates[property].reserve(anchor_deltas.size());
      }
    }
  }
  std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> derivedAdds;
  std::vector<std::tuple<vid_t, vid_t>> derivedDeletes;
  if (batchCountWrites) {
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    const auto outgoing = graph.GetGenericOutgoingGraphView(
        srcLabel, dstLabel, anchor_edge_label_, ts);
    const EdgeDataAccessor accessors[2] = {
        graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                  batchPropertyIds[0]),
        graph.GetEdgeDataAccessor(srcLabel, dstLabel, anchor_edge_label_,
                                  batchPropertyIds[1])};
    const size_t rowCountIndex =
        batchPropertyNames[0] == row_count_column_ ? 0 : 1;
    for (const auto& [key, deltas] : anchor_deltas) {
      const vid_t src = static_cast<vid_t>(key >> 32);
      const vid_t dst = static_cast<vid_t>(key & 0xFFFFFFFF);
      Property merged[2];
      for (const auto& [name, contribution, type] : deltas) {
        const size_t property = name == batchPropertyNames[0] ? 0 : 1;
        if (name != batchPropertyNames[property])
          THROW_RUNTIME_ERROR("Unexpected derived COUNT delta column");
        merged[property] = TypedAdd(merged[property], contribution, sign,
                                    type, wrapsRelAggregate(name));
      }
      if (merged[0].type() == DataTypeId::kEmpty &&
          merged[1].type() == DataTypeId::kEmpty)
        continue;

      NbrIterator matched;
      bool found = false;
      bool parallel = false;
      const auto edges = outgoing.get_edges(src);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() != dst)
          continue;
        if (found) {
          parallel = true;
          break;
        }
        matched = it;
        found = true;
      }
      if (!found) {
        const auto& rows = merged[rowCountIndex];
        if (rows.type() == DataTypeId::kEmpty || IsNumericZero(rows))
          continue;
        if (rows.as_int64() < 0)
          THROW_RUNTIME_ERROR(
              "FILL row-count underflow for missing derived aggregate group");
        std::vector<Property> values;
        values.reserve(2);
        for (size_t property = 0; property < 2; ++property) {
          if (merged[property].type() != DataTypeId::kEmpty)
            ValidateStoredAggregateCount(target_name_, *batchColumns[property],
                                         Property(), merged[property], +1,
                                         merged[property], src, dst);
          values.push_back(merged[property].type() == DataTypeId::kEmpty
                               ? get_default_value(DataTypeId::kInt64)
                               : merged[property]);
        }
        derivedAdds.emplace_back(src, dst, std::move(values));
        continue;
      }

      const auto& rowDelta = merged[rowCountIndex];
      const bool startsNewGroup =
          rowDelta.type() != DataTypeId::kEmpty &&
          rowDelta.as_int64() > 0 &&
          (accessors[rowCountIndex].get_data(matched).type() ==
               DataTypeId::kEmpty ||
           IsNumericZero(accessors[rowCountIndex].get_data(matched)));
      Property nextValues[2];
      bool write[2] = {false, false};
      for (size_t property = 0; property < 2; ++property) {
        write[property] = merged[property].type() != DataTypeId::kEmpty ||
                          startsNewGroup;
        if (!write[property])
          continue;
        nextValues[property] = TypedAdd(
            startsNewGroup ? Property() : accessors[property].get_data(matched),
            merged[property].type() == DataTypeId::kEmpty
                ? get_default_value(DataTypeId::kInt64)
                : merged[property],
            +1, DataTypeId::kInt64,
            batchColumns[property]->wrapsSignedArithmetic);
        ValidateStoredAggregateCount(
            target_name_, *batchColumns[property],
            startsNewGroup ? Property() : accessors[property].get_data(matched),
            merged[property].type() == DataTypeId::kEmpty
                ? get_default_value(DataTypeId::kInt64)
                : merged[property],
            +1, nextValues[property], src, dst);
      }
      if (write[rowCountIndex] && nextValues[rowCountIndex].as_int64() < 0)
        THROW_RUNTIME_ERROR(
            "FILL row-count underflow in derived aggregate group");
      if (write[rowCountIndex] && IsNumericZero(nextValues[rowCountIndex])) {
        derivedDeletes.emplace_back(src, dst);
        continue;
      }
      for (size_t property = 0; property < 2; ++property) {
        if (!write[property])
          continue;
        if (parallel) {
          if (!txn->UpdateEdgeProperty(srcLabel, src, dstLabel, dst,
                  anchor_edge_label_, matched.get_offset(), -1,
                  batchPropertyIds[property], nextValues[property]))
            THROW_RUNTIME_ERROR("Transactional FILL edge property write failed");
        } else {
          batchUpdates[property].emplace_back(
              src, dst, matched.get_offset(), nextValues[property]);
        }
      }
    }
  } else {
  for (auto& [key, deltas] : anchor_deltas) {
    const vid_t src = static_cast<vid_t>(key >> 32);
    const vid_t dst = static_cast<vid_t>(key & 0xFFFFFFFF);
    std::unordered_map<std::string_view, Property> merged;
    for (const auto& [name, contribution, type] : deltas)
      merged[name] = TypedAdd(merged[name], contribution, sign, type,
                              wrapsRelAggregate(name));
    if (merged.empty())
      continue;
    const bool derived = anchor_edge_pos_ == UINT32_MAX;
    if (derived && row_count_column_.empty())
      THROW_RUNTIME_ERROR("Derived aggregate FILL requires hidden row-count state; rebuild the index");
    bool found = false;
    for (const auto& [srcLabel, dstLabel] : anchor_label_pairs_) {
      auto outgoing = graph.GetGenericOutgoingGraphView(
          srcLabel, dstLabel, anchor_edge_label_, ts);
      auto edges = outgoing.get_edges(src);
      if (!derived) {
        size_t carriers = 0;
        for (auto carrier = edges.begin(); carrier != edges.end(); ++carrier)
          if (carrier.get_vertex() == dst) ++carriers;
        if (carriers > 1)
          THROW_RUNTIME_ERROR("Aggregate FILL requires a unique existing carrier per endpoint pair");
      }
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() != dst)
          continue;
        found = true;
        bool startsNewGroup = false;
        const auto rowCountDelta = merged.find(row_count_column_);
        if (!row_count_column_.empty() && rowCountDelta != merged.end() &&
            rowCountDelta->second.as_int64() > 0) {
          auto accessor = graph.GetEdgeDataAccessor(
              srcLabel, dstLabel, anchor_edge_label_, row_count_column_);
          const auto currentRows = accessor.get_data(it);
          startsNewGroup = currentRows.type() == DataTypeId::kEmpty ||
                           IsNumericZero(currentRows);
        }
        std::unordered_map<std::string, Property> newValues;
        for (const auto& col : aggregate_columns_) {
          auto delta = merged.find(col.targetPropName);
          if (col.isFinalizer || (delta == merged.end() && !startsNewGroup))
            continue;
          auto accessor = graph.GetEdgeDataAccessor(
              srcLabel, dstLabel, anchor_edge_label_, col.targetPropName);
          const auto current =
              startsNewGroup ? Property() : accessor.get_data(it);
          const auto contribution = delta == merged.end()
              ? get_default_value(col.targetType) : delta->second;
          newValues[col.targetPropName] = TypedAdd(
              current, contribution, +1, col.targetType,
              col.wrapsSignedArithmetic);
          ValidateStoredAggregateCount(target_name_, col, current,
                                       contribution, +1,
                                       newValues[col.targetPropName], src, dst);
        }
        for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
          const auto& col = aggregate_columns_[ci];
          auto state = newValues.find(col.finalizerStatePropName);
          if (col.isFinalizer && state != newValues.end() && finalizers[ci])
            newValues[col.targetPropName] =
                EvalFinalizer(col, state->second, *finalizers[ci]);
        }
        const auto rows = newValues.find(row_count_column_);
        if (derived && rows != newValues.end() && rows->second.as_int64() < 0)
          THROW_RUNTIME_ERROR(
              "FILL row-count underflow in derived aggregate group");
        if (derived && rows != newValues.end() && IsNumericZero(rows->second)) {
          derivedDeletes.emplace_back(src, dst);
          break;
        }
        // [merge] selection: an emptied stored group returns to declared defaults.
        if (!derived && rows != newValues.end() && IsNumericZero(rows->second)) {
          const auto& targetSchema = graph.schema().get_edge_schema(
              srcLabel, dstLabel, anchor_edge_label_);
          const auto& defaults = targetSchema->get_default_property_values();
          for (const auto& col : aggregate_columns_) {
            if (col.targetPropName.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX))
              continue;
            const auto property = targetSchema->get_property_index(col.targetPropName);
            if (property >= 0 && static_cast<size_t>(property) < defaults.size())
              newValues[col.targetPropName] = defaults[property];
          }
        }
        int32_t ieOffset = -1;
        if (!skipIncomingOffset) {
          auto incoming = graph.GetGenericIncomingGraphView(
              dstLabel, srcLabel, anchor_edge_label_, ts);
          ieOffset = search_other_offset_with_cur_offset(
              outgoing, incoming, src, dst, it.get_offset(),
              graph.schema().get_edge_properties(srcLabel, dstLabel,
                                                 anchor_edge_label_));
        }
        for (const auto& [name, value] : newValues) {
          const auto prop = graph.schema().get_edge_schema(
              srcLabel, dstLabel, anchor_edge_label_)->get_property_index(name);
          if (txn) {
            if (!txn->UpdateEdgeProperty(srcLabel, src, dstLabel, dst,
                    anchor_edge_label_, it.get_offset(), ieOffset, prop, value))
              THROW_RUNTIME_ERROR("Transactional FILL edge property write failed");
          } else {
            auto status = graph.UpdateEdgeProperty(srcLabel, src, dstLabel, dst,
                anchor_edge_label_, it.get_offset(), ieOffset, prop, value, ts);
            if (!status.ok())
              THROW_RUNTIME_ERROR("FILL edge property write failed: " + status.ToString());
          }
        }
        break;
      }
      if (found)
        break;
    }
    if (found || !derived)
      continue;
    const auto rows = merged.find(row_count_column_);
    if (rows == merged.end() || IsNumericZero(rows->second))
      continue;
    if (rows->second.as_int64() < 0)
      THROW_RUNTIME_ERROR("FILL row-count underflow for missing derived aggregate group");
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    const auto names = graph.schema().get_edge_property_names(
        srcLabel, dstLabel, anchor_edge_label_);
    const auto types = graph.schema().get_edge_properties_id(
        srcLabel, dstLabel, anchor_edge_label_);
    for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
      const auto& col = aggregate_columns_[ci];
      const auto result = merged.find(col.targetPropName);
      if (result != merged.end())
        ValidateStoredAggregateCount(target_name_, col, Property(),
                                     result->second, +1, result->second,
                                     src, dst);
      auto state = merged.find(col.finalizerStatePropName);
      if (col.isFinalizer && state != merged.end() && finalizers[ci])
        merged[col.targetPropName] = EvalFinalizer(col, state->second, *finalizers[ci]);
    }
    std::vector<Property> values;
    for (size_t i = 0; i < names.size(); ++i) {
      const auto value = merged.find(names[i]);
      values.push_back(value == merged.end() ? get_default_value(types[i]) : value->second);
    }
    derivedAdds.emplace_back(src, dst, std::move(values));
  }
  }

  if (batchCountWrites) {
    const auto [srcLabel, dstLabel] = anchor_label_pairs_.front();
    for (size_t property = 0; property < 2; ++property) {
      if (!batchUpdates[property].empty() &&
          !txn->UpdateEdgePropertyBatch(
              srcLabel, dstLabel, anchor_edge_label_,
              batchPropertyIds[property], batchUpdates[property],
              max_maintenance_workers_)) {
        THROW_RUNTIME_ERROR("Transactional FILL batch edge property write failed");
      }
    }
  }
  if (batchProfile)
    LOG(INFO) << "RelWritebackProfile target=" << target_name_
              << " rows=" << anchor_deltas.size()
              << " elapsed_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     std::chrono::steady_clock::now() - batchStarted).count();

  if (!derivedDeletes.empty()) {
    const auto lp = anchor_label_pairs_.front();
    if (txn != nullptr) {
      auto status = txn->BatchDeleteEdges(
          lp.first, lp.second, anchor_edge_label_, derivedDeletes);
      if (!status.ok()) {
        THROW_RUNTIME_ERROR(
            "ApplyBatchRelDelta: deleting derived aggregate "
            "edges failed: " +
            status.ToString());
      }
    } else if (fill_registry_ != nullptr) {
      fill_registry_->CascadeBatchDeleteEdges(
          graph, ts, lp.first, lp.second, anchor_edge_label_, derivedDeletes, alloc);
    } else {
      auto status = graph.BatchDeleteEdges(lp.first, lp.second,
                                           anchor_edge_label_, derivedDeletes);
      if (!status.ok()) {
        THROW_RUNTIME_ERROR(
            "ApplyBatchRelDelta: deleting derived aggregate "
            "edges failed: " +
            status.ToString());
      }
    }
  }
  if (!derivedAdds.empty()) {
    const auto lp = anchor_label_pairs_.front();
    if (txn != nullptr) {
      auto status = txn->BatchAddEdges(lp.first, lp.second, anchor_edge_label_,
                                       derivedAdds);
      if (!status.ok()) {
        THROW_RUNTIME_ERROR(
            "ApplyBatchRelDelta: creating derived aggregate "
            "edges failed: " +
            status.ToString());
      }
    } else {
      if (alloc == nullptr) {
        THROW_RUNTIME_ERROR(
            "ApplyBatchRelDelta: null allocator while creating derived "
            "aggregate edges");
      }
      if (fill_registry_ != nullptr) {
        fill_registry_->CascadeBatchAddEdges(
            graph, ts, lp.first, lp.second, anchor_edge_label_, derivedAdds,
            *alloc);
      } else {
        const auto& edgeTable =
            graph.get_edge_table(lp.first, lp.second, anchor_edge_label_);
        const size_t required = edgeTable.Size() + derivedAdds.size();
        if (required > edgeTable.Capacity()) {
          const size_t capacity =
              required < 4096 ? 4096 : required + (required + 4) / 5;
          auto status = graph.EnsureCapacity(lp.first, lp.second,
                                             anchor_edge_label_, capacity);
          if (!status.ok()) {
            THROW_RUNTIME_ERROR(
                "ApplyBatchRelDelta: growing derived aggregate "
                "edge table failed: " +
                status.ToString());
          }
        }
        graph.BatchAddEdges(lp.first, lp.second, anchor_edge_label_,
                            derivedAdds, ts, *alloc);
      }
    }
  }
}

void PatternMaterializedIndex::ApplyBatchDerivedRelAggregateDeltasParallel(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<std::pair<vid_t, vid_t>>& sortedEdges, label_t edge_label,
    label_t src_label, label_t dst_label, int64_t sign, UpdateTransaction* txn,
    Allocator* alloc) {
  const size_t num_edges = sortedEdges.size();
  size_t collection_workers = std::min<size_t>(
      max_maintenance_workers_,
      (num_edges + kMinEdgesPerThread - 1) / kMinEdgesPerThread);
  collection_workers = std::max<size_t>(1, collection_workers);

  VLOG(1) << "Derived REL maintenance pipeline target=" << target_name_
          << " edges=" << num_edges
          << " collection_workers=" << collection_workers;

  // Stage 1: each worker traverses a disjoint changed-edge range and only
  // collects complete derivations. No aggregate state or graph state is
  // modified in this stage.
  std::vector<std::vector<Derivation>> worker_derivations(collection_workers);
  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  auto record_failure = [&](const std::exception& e) {
    failed.store(true, std::memory_order_relaxed);
    std::lock_guard<std::mutex> guard(error_mutex);
    if (first_error.empty())
      first_error = e.what();
  };

  std::vector<std::thread> workers;
  workers.reserve(collection_workers);
  for (size_t worker = 0; worker < collection_workers; ++worker) {
    const size_t begin = num_edges * worker / collection_workers;
    const size_t end = num_edges * (worker + 1) / collection_workers;
    workers.emplace_back([&, worker, begin, end]() {
      try {
        auto& local_derivations = worker_derivations[worker];
        for (size_t i = begin;
             i < end && !failed.load(std::memory_order_relaxed); ++i) {
          const auto [src, dst] = sortedEdges[i];
          for (size_t plan_idx = 0; plan_idx < traversal_plans_.size();
               ++plan_idx) {
            const auto& plan = traversal_plans_[plan_idx];
            if (plan.edgeLabel != edge_label)
              continue;

            auto derivations = CompleteAnchoredMatch(graph, ts, plan_idx, src,
                                                     dst, src_label, dst_label);
            for (auto& derivation : derivations) {
              const vid_t anchor_src = derivation.nodeVids[anchor_src_pos_];
              const vid_t anchor_dst = derivation.nodeVids[anchor_dst_pos_];
              if (anchor_src == kInvalidVid || anchor_dst == kInvalidVid)
                continue;
              local_derivations.push_back(std::move(derivation));
            }
          }
        }
      } catch (const std::exception& e) { record_failure(e); }
    });
  }
  for (auto& worker : workers)
    worker.join();
  if (failed.load(std::memory_order_relaxed)) {
    throw std::runtime_error(
        "ApplyBatchDerivedRelAggregateDeltasParallel collection failed: " +
        first_error);
  }

  size_t derivation_count = 0;
  for (const auto& derivations : worker_derivations)
    derivation_count += derivations.size();
  if (derivation_count == 0)
    return;

  std::vector<Derivation> all_derivations;
  all_derivations.reserve(derivation_count);
  // Concatenating worker ranges in worker order keeps the input deterministic.
  for (auto& derivations : worker_derivations) {
    all_derivations.insert(all_derivations.end(),
                           std::make_move_iterator(derivations.begin()),
                           std::make_move_iterator(derivations.end()));
  }

  // Stage 2: one global set-union. This is required for recursive patterns
  // and batches where several changed edges belong to the same match.
  deduplicateDerivations(all_derivations);

  // Stage 3: split the globally unique rows into deterministic contiguous
  // ranges. Each worker binds private expression evaluators and builds a
  // worker-local anchor map; graph state remains read-only.
  const size_t aggregate_workers =
      std::min(collection_workers, all_derivations.size());
  std::vector<RelDeltaMap> worker_deltas(aggregate_workers);
  auto accumulate_delta = [this](std::vector<RelDelta>& target,
                             std::string_view property_name, Property contribution,
                             DataTypeId target_type) {
    for (auto& [existing_name, existing_contribution, existing_type] : target) {
      if (existing_name == property_name) {
        existing_contribution = TypedAdd(existing_contribution, contribution,
                                         /*sign=*/+1, existing_type,
                                         wrapsRelAggregate(existing_name));
        return;
      }
    }
    target.emplace_back(property_name, std::move(contribution),
                        target_type);
  };
  failed.store(false, std::memory_order_relaxed);
  first_error.clear();
  workers.clear();
  workers.reserve(aggregate_workers);
  for (size_t worker = 0; worker < aggregate_workers; ++worker) {
    const size_t begin = all_derivations.size() * worker / aggregate_workers;
    const size_t end =
        all_derivations.size() * (worker + 1) / aggregate_workers;
    workers.emplace_back([&, worker, begin, end]() {
      try {
        std::vector<Derivation> local_derivations(
            all_derivations.begin() + begin, all_derivations.begin() + end);
        std::vector<std::unique_ptr<execution::BindedExprBase>> bound_asts;
        BindAstColumns(graph, ts, bound_asts);

        std::vector<std::vector<Property>> batch_contributions(
            aggregate_columns_.size());
        for (size_t column = 0; column < aggregate_columns_.size(); ++column) {
          if (bound_asts[column] == nullptr)
            continue;
          batch_contributions[column] =
              EvalAstContributionsBatch(
                  pattern_ir_, aggregate_columns_[column], local_derivations,
                  *bound_asts[column]);
        }

        auto& local_deltas = worker_deltas[worker];
        for (size_t row = 0; row < local_derivations.size(); ++row) {
          const auto& derivation = local_derivations[row];
          const vid_t anchor_src = derivation.nodeVids[anchor_src_pos_];
          const vid_t anchor_dst = derivation.nodeVids[anchor_dst_pos_];
          const uint64_t key = (static_cast<uint64_t>(anchor_src) << 32) |
                               static_cast<uint64_t>(anchor_dst);
          for (size_t column = 0; column < aggregate_columns_.size();
               ++column) {
            const auto& aggregate_column = aggregate_columns_[column];
            if (aggregate_column.targetPropName.empty())
              continue;
            Property contribution;
            if (bound_asts[column] != nullptr) {
              contribution = std::move(batch_contributions[column][row]);
            } else {
              contribution =
                  ComputeContribution(graph, ts, aggregate_column, derivation);
            }
            if (contribution.type() == DataTypeId::kEmpty)
              continue;
            accumulate_delta(local_deltas[key], aggregate_column.targetPropName,
                             std::move(contribution),
                             aggregate_column.targetType);
          }
        }
      } catch (const std::exception& e) { record_failure(e); }
    });
  }
  for (auto& worker : workers)
    worker.join();
  if (failed.load(std::memory_order_relaxed)) {
    throw std::runtime_error(
        "ApplyBatchDerivedRelAggregateDeltasParallel aggregation failed: " +
        first_error);
  }

  // Reduce one partial aggregate per worker in worker order so floating-point
  // aggregate order is stable across runs. The reduction only combines
  // private maps and does not touch graph state.
  RelDeltaMap merged_deltas = std::move(worker_deltas[0]);
  for (size_t worker = 1; worker < aggregate_workers; ++worker) {
    for (auto& [key, deltas] : worker_deltas[worker]) {
      auto& target = merged_deltas[key];
      for (auto& [property_name, contribution, target_type] : deltas) {
        accumulate_delta(target, property_name,
                         std::move(contribution), target_type);
      }
    }
  }

  // Stage 4: retain the original single-threaded derived-edge lifecycle.
  ApplyMergedRelAggregateDeltas(graph, ts, merged_deltas, sign, txn, alloc);
}

void PatternMaterializedIndex::ApplyBatchRelAggregateDeltasParallel(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<std::pair<vid_t, vid_t>>& sortedEdges, label_t edge_label,
    label_t src_label, label_t dst_label, int64_t sign,
    UpdateTransaction* txn) {
  (void) txn;
  const size_t num_edges = sortedEdges.size();

  // Cap at the database's configured worker count and ensure each worker has
  // enough edges to amortize thread creation.
  auto num_threads = std::min<size_t>(
      max_maintenance_workers_,
      (num_edges + kMinEdgesPerThread - 1) / kMinEdgesPerThread);
  if (num_threads < 1)
    num_threads = 1;

  // Per-worker local anchor_deltas maps.
  using DeltaMap = RelDeltaMap;
  std::vector<DeltaMap> worker_deltas(num_threads);

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  for (size_t worker = 0; worker < num_threads; ++worker) {
    const size_t begin = num_edges * worker / num_threads;
    const size_t end = num_edges * (worker + 1) / num_threads;
    workers.emplace_back([&, worker, begin, end]() {
      try {
        auto& local = worker_deltas[worker];
        // bind is not documented thread-safe: private copy per worker.
        std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
        BindAstColumns(graph, ts, boundAsts);

        // Collect this worker's derivations, then bulk-evaluate each AST
        // column over the whole worker row set (multi-row Context).
        std::vector<Derivation> allDerivs;
        std::vector<uint64_t> anchorKeys;
        for (size_t i = begin;
             i < end && !failed.load(std::memory_order_relaxed); ++i) {
          vid_t src = sortedEdges[i].first;
          vid_t dst = sortedEdges[i].second;
          for (size_t planIdx = 0; planIdx < traversal_plans_.size();
               ++planIdx) {
            const auto& plan = traversal_plans_[planIdx];
            if (plan.edgeLabel != edge_label)
              continue;

            auto derivations = CompleteAnchoredMatch(graph, ts, planIdx, src,
                                                     dst, src_label, dst_label);
            for (auto& deriv : derivations) {
              vid_t anchorSrc = deriv.nodeVids[anchor_src_pos_];
              vid_t anchorDst = deriv.nodeVids[anchor_dst_pos_];
              if (anchorSrc == kInvalidVid || anchorDst == kInvalidVid)
                continue;

              uint64_t key = (static_cast<uint64_t>(anchorSrc) << 32) |
                             static_cast<uint64_t>(anchorDst);
              anchorKeys.push_back(key);
              allDerivs.push_back(std::move(deriv));
            }
          }
        }
        if (allDerivs.empty())
          return;

        std::vector<std::vector<Property>> batchContribs(
            aggregate_columns_.size());
        for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
          if (boundAsts[ci] == nullptr)
            continue;
          batchContribs[ci] = EvalAstContributionsBatch(
              pattern_ir_, aggregate_columns_[ci], allDerivs, *boundAsts[ci]);
        }

        for (size_t r = 0; r < allDerivs.size(); ++r) {
          uint64_t key = anchorKeys[r];
          for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
            const auto& col = aggregate_columns_[ci];
            if (col.targetPropName.empty())
              continue;
            Property contrib;
            if (boundAsts[ci] != nullptr) {
              contrib = std::move(batchContribs[ci][r]);
            } else {
              contrib = ComputeContribution(graph, ts, col, allDerivs[r]);
            }
            if (contrib.type() == DataTypeId::kEmpty)
              continue;
            local[key].emplace_back(col.targetPropName, std::move(contrib),
                                    col.targetType);
          }
        }
      } catch (const std::exception& e) {
        failed.store(true, std::memory_order_relaxed);
        std::lock_guard<std::mutex> guard(error_mutex);
        if (first_error.empty()) {
          first_error = e.what();
        }
      }
    });
  }

  for (auto& w : workers) {
    w.join();
  }

  if (failed.load(std::memory_order_relaxed)) {
    throw std::runtime_error(
        "ApplyBatchRelAggregateDeltasParallel: worker failed: " + first_error);
  }

  // Merge all worker-local delta maps into a single map.
  DeltaMap merged_deltas = std::move(worker_deltas[0]);
  for (size_t w = 1; w < num_threads; ++w) {
    for (auto& [key, deltas] : worker_deltas[w]) {
      auto& target = merged_deltas[key];
      if (target.empty()) {
        target = std::move(deltas);
      } else {
        target.insert(target.end(), std::make_move_iterator(deltas.begin()),
                      std::make_move_iterator(deltas.end()));
      }
    }
  }

  ApplyMergedRelAggregateDeltas(graph, ts, merged_deltas, sign, txn,
                                /*alloc=*/nullptr);
}

// Keep large event batches clustered by source without comparison sorting.
// The source radix pass is stable, so an
// input ordered by event ID has the same (source,event ID) order as std::sort.
EdgeChangeBatch SortRelCountChanges(const EdgeChangeBatch& changes) {
  EdgeChangeBatch sorted = changes;
  if (sorted.size() < 8192 ||
      !std::is_sorted(sorted.begin(), sorted.end(),
                      [](const auto& lhs, const auto& rhs) {
                        return lhs.eventId < rhs.eventId;
                      })) {
    std::sort(sorted.begin(), sorted.end(), [](const auto& lhs,
                                               const auto& rhs) {
      return std::tie(lhs.identity.src, lhs.eventId) <
             std::tie(rhs.identity.src, rhs.eventId);
    });
    return sorted;
  }
  EdgeChangeBatch scratch(sorted.size());
  for (unsigned shift = 0; shift < 32; shift += 8) {
    std::array<size_t, 256> offsets{};
    for (const auto& change : sorted)
      ++offsets[(uint32_t(change.identity.src) >> shift) & 0xff];
    size_t next = 0;
    for (auto& offset : offsets) {
      const size_t size = offset;
      offset = next;
      next += size;
    }
    for (auto& change : sorted)
      scratch[offsets[(uint32_t(change.identity.src) >> shift) & 0xff]++] =
          std::move(change);
    sorted.swap(scratch);
  }
  return sorted;
}

// Batch overrides — public interface.

void PatternMaterializedIndex::OnEdgesBatchInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges,
    Allocator& alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, edges));
    return;
  }
  if (edges.empty())
    return;
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgesBatchInserted(graph, ts, edge_label, src_label,
                                       dst_label, edges, alloc);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                     src_label, dst_label, edges);
  const bool unsortedInput =
      CanUseUnsortedNodeBatch(edge_label, changes.size());
  if (!unsortedInput) {
    // L2b: Sort by source VID for CSR cache locality.
    std::sort(changes.begin(), changes.end(), [](const auto& a,
                                                 const auto& b) {
      return a.identity.src < b.identity.src;
    });
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/+1);
  } else {
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/+1, nullptr,
                                 &alloc);
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgesBatchDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges,
    Allocator* alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, edges));
    return;
  }
  if (edges.empty())
    return;
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgesBatchDeleted(graph, ts, edge_label, src_label,
                                      dst_label, edges);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                     src_label, dst_label, edges);
  if (!CanUseUnsortedNodeBatch(edge_label, changes.size())) {
    std::sort(changes.begin(), changes.end(), [](const auto& a,
                                                 const auto& b) {
      return a.identity.src < b.identity.src;
    });
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/-1);
  } else {
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/-1, nullptr, alloc);
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgesBatchInserted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label, src_label,
                            dst_label, edges));
    return;
  }
  if (edges.empty())
    return;

  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgesBatchInserted(txn, edge_label, src_label, dst_label,
                                       edges);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  auto changes = EndpointOnlyChanges(EdgeChangeKind::INSERT, edge_label,
                                     src_label, dst_label, edges);
  if (!CanUseUnsortedNodeBatch(edge_label, changes.size())) {
    std::sort(changes.begin(), changes.end(), [](const auto& a,
                                                 const auto& b) {
      return a.identity.src < b.identity.src;
    });
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/+1, &txn);
  } else {
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/+1, &txn);
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgesBatchDeleted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label, src_label,
                            dst_label, edges));
    return;
  }
  if (edges.empty())
    return;

  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, edge_label, src_label,
                                         dst_label)) {
        strategy->OnEdgesBatchDeleted(txn, edge_label, src_label, dst_label,
                                      edges);
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  auto changes = EndpointOnlyChanges(EdgeChangeKind::DELETE, edge_label,
                                     src_label, dst_label, edges);
  if (!CanUseUnsortedNodeBatch(edge_label, changes.size())) {
    std::sort(changes.begin(), changes.end(), [](const auto& a,
                                                 const auto& b) {
      return a.identity.src < b.identity.src;
    });
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/-1, &txn);
  } else {
    ApplyBatchRelAggregateDeltas(graph, ts, changes, /*sign=*/-1, &txn);
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgeInserted(UpdateTransaction& txn,
                                              const EdgeChange& change) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EdgeChangeBatch{change});
    return;
  }
  OnEdgesBatchInserted(txn, EdgeChangeBatch{change});
}

void PatternMaterializedIndex::OnEdgeDeleted(UpdateTransaction& txn,
                                             const EdgeChange& change) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), EdgeChangeBatch{change});
    return;
  }
  try {
    OnEdgesBatchDeleted(txn, EdgeChangeBatch{change});
  } catch (const std::exception& error) {
    const auto& edge = change.identity;
    THROW_RUNTIME_ERROR(common::stringFormat(
        "FILL DELETE maintenance failed: target={} source_table=({},{},{}) "
        "source_endpoints=({},{}) source_offsets=({},{}) event_id={}: {}",
        target_name_, static_cast<unsigned>(edge.srcLabel),
        static_cast<unsigned>(edge.edgeLabel),
        static_cast<unsigned>(edge.dstLabel), edge.src, edge.dst,
        edge.oeOffset, edge.ieOffset, change.eventId, error.what()));
  }
}

void PatternMaterializedIndex::OnEdgesBatchInserted(
    UpdateTransaction& txn, const EdgeChangeBatch& changes) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), changes);
    return;
  }
  if (changes.empty())
    return;
  const auto& table = changes.front().identity;
  std::optional<std::vector<std::pair<vid_t, vid_t>>> endpoints;
  auto getEndpoints = [&]() -> const std::vector<std::pair<vid_t, vid_t>>& {
    if (!endpoints.has_value()) {
      endpoints = EdgeChangeEndpoints(changes);
    }
    return *endpoints;
  };
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                         table.srcLabel, table.dstLabel)) {
        strategy->OnEdgesBatchInserted(txn, table.edgeLabel, table.srcLabel,
                                       table.dstLabel, getEndpoints());
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    if (CanUseUnsortedNodeBatch(table.edgeLabel, changes.size())) {
      ApplyBatchNodeAggregateDeltas(txn.graph(), txn.timestamp(), changes,
                                    /*sign=*/+1, &txn);
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a,
                                                 const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchNodeAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                    /*sign=*/+1, &txn);
    }
  } else {
    // A single-occurrence COUNT pipeline consumes each event by its
    // identity and groups output by target key. Its result is independent of
    // event order, so avoid copying and sorting large update batches here.
    const bool derivedTwoCount =
        anchor_edge_pos_ == UINT32_MAX && aggregate_columns_.size() == 2 &&
        std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                      [&](const auto& plan) {
                        return plan.edgeLabel == table.edgeLabel;
                      }) == 1;
    if (derivedTwoCount) {
      const bool unsortedCount =
          predicate_expr_ == nullptr && !row_count_column_.empty() &&
          pattern_ir_.nodesInfo.size() == 4 &&
          pattern_ir_.relsInfo.size() == 3 && path_edges_.size() == 3 &&
          anchor_label_pairs_.size() == 1 &&
          std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                      [](const auto& col) {
                        return col.funcType == AggregateFuncType::kCount &&
                               col.targetType == DataTypeId::kInt64 &&
                               !col.isFinalizer && !col.wrapsSignedArithmetic;
                      });
      if (unsortedCount) {
        ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), changes,
                                     /*sign=*/+1, &txn);
      } else {
        auto sorted = SortRelCountChanges(changes);
        ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                     /*sign=*/+1, &txn);
      }
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                   /*sign=*/+1, &txn);
    }
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgesBatchDeleted(
    UpdateTransaction& txn, const EdgeChangeBatch& changes) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(txn.graph(), txn.timestamp(), changes);
    return;
  }
  if (changes.empty())
    return;
  const auto& table = changes.front().identity;
  std::optional<std::vector<std::pair<vid_t, vid_t>>> endpoints;
  auto getEndpoints = [&]() -> const std::vector<std::pair<vid_t, vid_t>>& {
    if (!endpoints.has_value()) {
      endpoints = EdgeChangeEndpoints(changes);
    }
    return *endpoints;
  };
  auto dispatchStrategies = [&]() {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                         table.srcLabel, table.dstLabel)) {
        strategy->OnEdgesBatchDeleted(txn, table.edgeLabel, table.srcLabel,
                                      table.dstLabel, getEndpoints());
      }
    }
  };
  if (!general_pattern_strategy_enabled_) {
    dispatchStrategies();
    return;
  }

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    if (CanUseUnsortedNodeBatch(table.edgeLabel, changes.size())) {
      ApplyBatchNodeAggregateDeltas(txn.graph(), txn.timestamp(), changes,
                                    /*sign=*/-1, &txn);
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a,
                                                 const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchNodeAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                    /*sign=*/-1, &txn);
    }
  } else {
    const bool derivedTwoCount =
        anchor_edge_pos_ == UINT32_MAX && aggregate_columns_.size() == 2 &&
        std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                      [&](const auto& plan) {
                        return plan.edgeLabel == table.edgeLabel;
                      }) == 1;
    if (derivedTwoCount) {
      const bool unsortedCount =
          predicate_expr_ == nullptr && !row_count_column_.empty() &&
          pattern_ir_.nodesInfo.size() == 4 &&
          pattern_ir_.relsInfo.size() == 3 && path_edges_.size() == 3 &&
          anchor_label_pairs_.size() == 1 &&
          std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                      [](const auto& col) {
                        return col.funcType == AggregateFuncType::kCount &&
                               col.targetType == DataTypeId::kInt64 &&
                               !col.isFinalizer && !col.wrapsSignedArithmetic;
                      });
      if (unsortedCount) {
        ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), changes,
                                     /*sign=*/-1, &txn);
      } else {
        auto sorted = SortRelCountChanges(changes);
        ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                     /*sign=*/-1, &txn);
      }
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchRelAggregateDeltas(txn.graph(), txn.timestamp(), sorted,
                                   /*sign=*/-1, &txn);
    }
  }
  dispatchStrategies();
}

void PatternMaterializedIndex::OnEdgesBatchInserted(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    Allocator& alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, changes);
    return;
  }
  if (changes.empty())
    return;
  const auto& table = changes.front().identity;
  std::optional<std::vector<std::pair<vid_t, vid_t>>> endpoints;
  auto getEndpoints = [&]() -> const std::vector<std::pair<vid_t, vid_t>>& {
    if (!endpoints.has_value()) {
      endpoints = EdgeChangeEndpoints(changes);
    }
    return *endpoints;
  };
  if (!general_pattern_strategy_enabled_) {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                         table.srcLabel, table.dstLabel)) {
        strategy->OnEdgesBatchInserted(graph, ts, table.edgeLabel,
                                       table.srcLabel, table.dstLabel,
                                       getEndpoints(), alloc);
      }
    }
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    if (CanUseUnsortedNodeBatch(table.edgeLabel, changes.size())) {
      ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/+1, nullptr);
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a,
                                                 const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchNodeAggregateDeltas(graph, ts, sorted, /*sign=*/+1, nullptr);
    }
  } else {
    auto sorted = changes;
    std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) {
      return std::tie(a.identity.src, a.eventId) <
             std::tie(b.identity.src, b.eventId);
    });
    ApplyBatchRelAggregateDeltas(graph, ts, sorted, /*sign=*/+1, nullptr,
                                 &alloc);
  }
  for (const auto& strategy : strategy_delegates_) {
    if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                       table.srcLabel, table.dstLabel)) {
      strategy->OnEdgesBatchInserted(graph, ts, table.edgeLabel,
                                     table.srcLabel, table.dstLabel,
                                     getEndpoints(), alloc);
    }
  }
}

void PatternMaterializedIndex::OnEdgesBatchDeleted(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    Allocator* alloc) {
  if (source_runtime_) {
    MarkSourceEdgesAffected(graph, ts, changes);
    return;
  }
  if (changes.empty())
    return;
  const auto& table = changes.front().identity;
  std::optional<std::vector<std::pair<vid_t, vid_t>>> endpoints;
  auto getEndpoints = [&]() -> const std::vector<std::pair<vid_t, vid_t>>& {
    if (!endpoints.has_value()) {
      endpoints = EdgeChangeEndpoints(changes);
    }
    return *endpoints;
  };
  if (!general_pattern_strategy_enabled_) {
    for (const auto& strategy : strategy_delegates_) {
      if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                         table.srcLabel, table.dstLabel)) {
        strategy->OnEdgesBatchDeleted(graph, ts, table.edgeLabel,
                                      table.srcLabel, table.dstLabel,
                                      getEndpoints());
      }
    }
    return;
  }
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    if (CanUseUnsortedNodeBatch(table.edgeLabel, changes.size())) {
      ApplyBatchNodeAggregateDeltas(graph, ts, changes, /*sign=*/-1, nullptr);
    } else {
      auto sorted = changes;
      std::sort(sorted.begin(), sorted.end(), [](const auto& a,
                                                 const auto& b) {
        return std::tie(a.identity.src, a.eventId) <
               std::tie(b.identity.src, b.eventId);
      });
      ApplyBatchNodeAggregateDeltas(graph, ts, sorted, /*sign=*/-1, nullptr);
    }
  } else {
    auto sorted = changes;
    std::sort(sorted.begin(), sorted.end(), [](const auto& a, const auto& b) {
      return std::tie(a.identity.src, a.eventId) <
             std::tie(b.identity.src, b.eventId);
    });
    ApplyBatchRelAggregateDeltas(graph, ts, sorted, /*sign=*/-1, nullptr, alloc);
  }
  for (const auto& strategy : strategy_delegates_) {
    if (MaintainerWatchesPhysicalTable(*strategy, table.edgeLabel,
                                       table.srcLabel, table.dstLabel)) {
      strategy->OnEdgesBatchDeleted(graph, ts, table.edgeLabel, table.srcLabel,
                                    table.dstLabel, getEndpoints());
    }
  }
}

}  // namespace neug
