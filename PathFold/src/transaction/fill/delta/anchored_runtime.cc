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


execution::ParamsMap MakeFillMaintenancePipelineParams() {
  execution::ParamsMap params;
  params.insert_or_assign(execution::kInternalEnableFillRootLookupParam,
                          execution::Value::BOOLEAN(true));
  params.insert_or_assign(execution::kInternalEnableFillIntersectParallelParam,
                          execution::Value::BOOLEAN(true));
  params.insert_or_assign(execution::kInternalEnableFillScanParallelParam,
                          execution::Value::BOOLEAN(true));
  params.insert_or_assign(execution::kInternalEnableFillGroupByParallelParam,
                          execution::Value::BOOLEAN(false));
  return params;
}

bool PhysicalPlanContainsScan(const physical::PhysicalPlan& plan) {
  for (const auto& physicalOperator : plan.plan()) {
    const auto& op = physicalOperator.opr();
    if (op.has_scan()) {
      return true;
    }
    if (op.has_join() &&
        (PhysicalPlanContainsScan(op.join().left_plan()) ||
         PhysicalPlanContainsScan(op.join().right_plan()))) {
      return true;
    }
    if (op.has_apply() && PhysicalPlanContainsScan(op.apply().sub_plan())) {
      return true;
    }
    if (op.has_union_()) {
      for (const auto& subPlan : op.union_().sub_plans()) {
        if (PhysicalPlanContainsScan(subPlan)) {
          return true;
        }
      }
    }
    if (op.has_intersect()) {
      for (const auto& subPlan : op.intersect().sub_plans()) {
        if (PhysicalPlanContainsScan(subPlan)) {
          return true;
        }
      }
    }
  }
  return false;
}

// ---------------------------------------------------------------------------
// Phase E: contribution Project + GroupBy pushdown helpers. The stored
// per-column ASTs are ::common::Expression token streams — the same proto the
// physical Project operator consumes — so the pushed tail needs no binder
// round-trip, only a tag→alias remap and hand-built operator protos.
// ---------------------------------------------------------------------------

// Rewrite every variable tag in a stored contribution AST from pattern element
// position to the pipeline alias of that node/rel column. Finalizers (which
// reference kFillAggregateStateTag) never reach this function: they are
// recomputed by the writeback stage from the merged state column.
void RemapAstTagsToAliases(::common::Expression* expr,
                           const std::vector<int32_t>& nodeAliases,
                           const std::vector<int32_t>& relAliases) {
  for (auto& opr : *expr->mutable_operators()) {
    // CASE/scalar payloads carry their own expression streams. Remapping
    // only the outer postfix sequence can bind a label test to an unrelated
    // pipeline column whose alias happens to equal the original pattern tag.
    if (opr.has_case_()) {
      for (auto& branch : *opr.mutable_case_()->mutable_when_then_expressions()) {
        RemapAstTagsToAliases(branch.mutable_when_expression(), nodeAliases, relAliases);
        RemapAstTagsToAliases(branch.mutable_then_result_expression(), nodeAliases, relAliases);
      }
      RemapAstTagsToAliases(opr.mutable_case_()->mutable_else_result_expression(), nodeAliases, relAliases);
    } else if (opr.has_to_tuple()) {
      for (auto& field : *opr.mutable_to_tuple()->mutable_fields())
        RemapAstTagsToAliases(&field, nodeAliases, relAliases);
    } else if (opr.has_scalar_func()) {
      for (auto& argument : *opr.mutable_scalar_func()->mutable_parameters())
        RemapAstTagsToAliases(&argument, nodeAliases, relAliases);
    }
    if (!opr.has_var() || !opr.var().has_tag() || !opr.var().tag().has_id()) {
      continue;
    }
    const auto tag = opr.var().tag().id();
    int32_t alias = -1;
    if (tag >= 0 && static_cast<size_t>(tag) < nodeAliases.size()) {
      alias = nodeAliases[tag];
    } else if (tag >= 0) {
      const auto relTag = static_cast<size_t>(tag) - nodeAliases.size();
      if (relTag < relAliases.size())
        alias = relAliases[relTag];
    }
    if (alias < 0) {
      THROW_RUNTIME_ERROR(common::stringFormat(
          "Contribution AST references tag {} with no pipeline alias column",
          tag));
    }
    opr.mutable_var()->mutable_tag()->set_id(alias);
  }
}

// Constant-1 (INT64) contribution for COUNT columns. COUNT counts derivations
// regardless of argument nullability, mirroring the legacy per-derivation
// constant-one contribution.
std::unique_ptr<::common::Expression> MakeCountContributionExpr() {
  auto expr = std::make_unique<::common::Expression>();
  expr->add_operators()->mutable_const_()->set_i64(1);
  return expr;
}

std::unique_ptr<::common::IrDataType> MakePrimitiveIrType(DataTypeId type) {
  auto result = std::make_unique<::common::IrDataType>();
  auto* primitive = result->mutable_data_type();
  switch (type) {
  case DataTypeId::kInt64:
    primitive->set_primitive_type(::common::PrimitiveType::DT_SIGNED_INT64);
    break;
  case DataTypeId::kInt32:
    primitive->set_primitive_type(::common::PrimitiveType::DT_SIGNED_INT32);
    break;
  case DataTypeId::kDouble:
    primitive->set_primitive_type(::common::PrimitiveType::DT_DOUBLE);
    break;
  case DataTypeId::kFloat:
    primitive->set_primitive_type(::common::PrimitiveType::DT_FLOAT);
    break;
  default:
    return nullptr;
  }
  return result;
}

std::unique_ptr<::common::IrDataType> MakeVertexIrType() {
  auto result = std::make_unique<::common::IrDataType>();
  result->mutable_graph_type()->set_element_opt(
      ::common::GraphDataType::GraphElementOpt::
          GraphDataType_GraphElementOpt_VERTEX);
  return result;
}

// Largest alias referenced by the physical plan or the known input Context
// columns. Fresh aliases are allocated strictly above it so the appended
// operators cannot collide with any column produced or consumed by the plan.
int32_t CollectMaxAlias(const physical::PhysicalPlan& plan,
                        const std::vector<int32_t>& inputAliases) {
  int32_t maxAlias = -1;
  auto consider = [&](int32_t alias) {
    if (alias > maxAlias) {
      maxAlias = alias;
    }
  };
  for (const auto& op : plan.plan()) {
    for (const auto& meta : op.meta_data()) {
      consider(meta.alias());
    }
    const auto& opr = op.opr();
    if (opr.has_project()) {
      for (const auto& mapping : opr.project().mappings()) {
        if (mapping.has_alias()) {
          consider(mapping.alias().value());
        }
      }
    } else if (opr.has_group_by()) {
      for (const auto& mapping : opr.group_by().mappings()) {
        if (mapping.has_alias()) {
          consider(mapping.alias().value());
        }
      }
      for (const auto& func : opr.group_by().functions()) {
        if (func.has_alias()) {
          consider(func.alias().value());
        }
      }
    } else if (opr.has_scan()) {
      if (opr.scan().has_alias()) {
        consider(opr.scan().alias().value());
      }
    } else if (opr.has_edge()) {
      if (opr.edge().has_alias()) {
        consider(opr.edge().alias().value());
      }
    } else if (opr.has_vertex()) {
      if (opr.vertex().has_alias()) {
        consider(opr.vertex().alias().value());
      }
    } else if (opr.has_path()) {
      if (opr.path().has_alias()) {
        consider(opr.path().alias().value());
      }
    } else if (opr.has_unfold()) {
      if (opr.unfold().has_alias()) {
        consider(opr.unfold().alias().value());
      }
    }
  }
  for (const auto alias : inputAliases) {
    consider(alias);
  }
  return maxAlias;
}

// Append the pushed contribution tail:
//
//   Project(append): per pushable column, evaluate the stored contribution
//     AST (tag→alias remapped) or constant 1 (COUNT) into a fresh alias.
//   GroupBy: group by the target key vertex column(s), SUM each projected
//     contribution into a fresh alias.
//
// Returns false when any contribution column cannot be pushed (legacy
// label-check column without an AST, or an unsupported state type); the
// caller then keeps the derivation-based path for that occurrence.
bool AppendContributionAggregation(
    physical::PhysicalPlan& plan,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns,
    const std::vector<int32_t>& nodeAliases,
    const std::vector<int32_t>& relAliases,
    const std::vector<uint32_t>& keyPositions, bool nodeTarget,
    std::vector<int32_t>& partialAliases,
    std::array<int32_t, 2>& keyAliases) {
  partialAliases.assign(columns.size(), -1);

  // A column contributes a delta exactly when the corresponding writeback
  // loop consumes it; mirror those predicates so the pushed sums and the
  // legacy per-derivation contributions cover identical columns.
  // Finalizer columns contribute nothing per derivation (they are recomputed
  // at writeback from the merged state).
  auto contributes = [&](size_t ci) {
    const auto& col = columns[ci];
    if (col.isFinalizer) {
      return false;
    }
    return nodeTarget ? col.targetPropId >= 0 : !col.targetPropName.empty();
  };

  // Eligibility: every contribution-producing column must be pushable.
  size_t pushableCount = 0;
  for (size_t ci = 0; ci < columns.size(); ++ci) {
    if (!contributes(ci)) {
      continue;
    }
    ++pushableCount;
    const auto& col = columns[ci];
    const bool pushable =
        (col.funcType == AggregateFuncType::kCount && col.astExpr == nullptr) ||
        (col.funcType == AggregateFuncType::kSum &&
         col.astExpr != nullptr);
    if (!pushable || MakePrimitiveIrType(col.targetType) == nullptr) {
      return false;
    }
  }
  if (pushableCount == 0) {
    // Nothing to aggregate in the pipeline (for example a target that only
    // carries finalized visible columns); the derivation path stays cheaper.
    return false;
  }

  // Key vertex columns must be present in the plan output.
  for (const auto position : keyPositions) {
    if (position >= nodeAliases.size() || nodeAliases[position] < 0) {
      return false;
    }
  }

  // Input Context columns carry both node and relationship aliases; keep
  // fresh aliases strictly above every alias that can reach the appended
  // operators.
  std::vector<int32_t> inputAliases = nodeAliases;
  inputAliases.insert(inputAliases.end(), relAliases.begin(),
                      relAliases.end());
  int32_t nextAlias = CollectMaxAlias(plan, inputAliases) + 1;
  auto alloc = [&nextAlias]() { return nextAlias++; };

  auto projectPB = std::make_unique<::physical::Project>();
  projectPB->set_is_append(true);
  auto projectOprPB = std::make_unique<::physical::PhysicalOpr_Operator>();
  auto projectPhysical = std::make_unique<::physical::PhysicalOpr>();

  std::vector<int32_t> projectedAliases(columns.size(), -1);
  for (size_t ci = 0; ci < columns.size(); ++ci) {
    if (!contributes(ci)) {
      continue;
    }
    const auto& col = columns[ci];
    std::unique_ptr<::common::Expression> expr;
    if (col.funcType == AggregateFuncType::kCount) {
      expr = MakeCountContributionExpr();
    } else {
      expr = std::make_unique<::common::Expression>();
      expr->CopyFrom(*col.astExpr);
      RemapAstTagsToAliases(expr.get(), nodeAliases, relAliases);
    }
    const int32_t alias = alloc();
    auto mapping = projectPB->add_mappings();
    mapping->set_allocated_expr(expr.release());
    auto aliasPB = std::make_unique<::google::protobuf::Int32Value>();
    aliasPB->set_value(alias);
    mapping->set_allocated_alias(aliasPB.release());

    auto meta = projectPhysical->add_meta_data();
    meta->set_allocated_type(MakePrimitiveIrType(col.targetType).release());
    meta->set_alias(alias);
    projectedAliases[ci] = alias;
  }

  auto groupPB = std::make_unique<::physical::GroupBy>();
  auto groupOprPB = std::make_unique<::physical::PhysicalOpr_Operator>();
  auto groupPhysical = std::make_unique<::physical::PhysicalOpr>();

  for (size_t ki = 0; ki < keyPositions.size(); ++ki) {
    const int32_t alias = alloc();
    auto keyAliasPB = std::make_unique<::physical::GroupBy::KeyAlias>();
    keyAliasPB->mutable_key()->mutable_tag()->set_id(
        nodeAliases[keyPositions[ki]]);
    auto aliasPB = std::make_unique<::google::protobuf::Int32Value>();
    aliasPB->set_value(alias);
    keyAliasPB->set_allocated_alias(aliasPB.release());
    groupPB->mutable_mappings()->AddAllocated(keyAliasPB.release());

    auto meta = groupPhysical->add_meta_data();
    meta->set_allocated_type(MakeVertexIrType().release());
    meta->set_alias(alias);
    keyAliases[ki] = alias;
  }

  for (size_t ci = 0; ci < columns.size(); ++ci) {
    if (projectedAliases[ci] < 0) {
      continue;
    }
    const auto& col = columns[ci];
    const int32_t alias = alloc();
    auto funcPB = groupPB->add_functions();
    funcPB->mutable_vars()->Add()->mutable_tag()->set_id(
        projectedAliases[ci]);
    funcPB->set_aggregate(::physical::GroupBy_AggFunc_Aggregate_SUM);
    auto aliasPB = std::make_unique<::google::protobuf::Int32Value>();
    aliasPB->set_value(alias);
    funcPB->set_allocated_alias(aliasPB.release());

    auto meta = groupPhysical->add_meta_data();
    meta->set_allocated_type(MakePrimitiveIrType(col.targetType).release());
    meta->set_alias(alias);
    partialAliases[ci] = alias;
  }

  projectOprPB->set_allocated_project(projectPB.release());
  projectPhysical->set_allocated_opr(projectOprPB.release());
  plan.mutable_plan()->AddAllocated(projectPhysical.release());

  groupOprPB->set_allocated_group_by(groupPB.release());
  groupPhysical->set_allocated_opr(groupOprPB.release());
  plan.mutable_plan()->AddAllocated(groupPhysical.release());
  return true;
}
}  // namespace


void PatternMaterializedIndex::buildAnchoredRuntime(
    const FillIndexAuxInfo& aux, const Schema& schema,
    IGraphPlanner* planner) {
  if (!exists_predicates_.empty() || !presence_prop_ids_.empty() ||
      planner == nullptr || aux.getSourceQuery().empty() ||
      neug::fill::env(neug::fill::Flag::DisableAnchoredFillMaintenance) !=
          nullptr ||
      traversal_plans_.empty()) {
    return;
  }
  // A/B benchmark switch: keeps the anchored derivation pipeline but skips
  // the Phase-E contribution Project + GroupBy tail.
  const bool pushdownDisabled =
      neug::fill::env(neug::fill::Flag::DisableFillPushdown) != nullptr;
  auto runtime = std::make_unique<AnchoredRuntime>();
  runtime->occurrences.resize(traversal_plans_.size());
  size_t compiledOccurrences = 0;

  struct Bucket {
    uint64_t maxRows;
    uint64_t estimatedRows;
  };
  static constexpr Bucket kBuckets[] = {
      {1, 1}, {64, 64}, {4096, 4096},
      {std::numeric_limits<uint64_t>::max(), 65536}};
  const bool patternHasRecursiveRel = std::any_of(
      pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
      [](const common::RelInfo& rel) {
        return rel.relType != common::QueryRelType::NON_RECURSIVE;
      });

  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    const auto& traversal = traversal_plans_[planIdx];
    const auto& eventRel = pattern_ir_.relsInfo[traversal.eventEdgeIdx];
    if (eventRel.relType != common::QueryRelType::NON_RECURSIVE ||
        eventRel.edgeType == common::EdgeType::UNDIRECTED ||
        patternHasRecursiveRel) {
      continue;
    }

    const bool sharesPhysicalEventWithAnotherOccurrence = std::any_of(
        traversal_plans_.begin(), traversal_plans_.end(),
        [&](const CompiledTraversalPlan& candidate) {
          return candidate.edgeLabel == traversal.edgeLabel &&
                 candidate.eventEdgeIdx != traversal.eventEdgeIdx;
        });
    const auto eventEdgeIdx = traversal.eventEdgeIdx;
    std::string anchorUniqueName =
        pattern_ir_.relsInfo[eventEdgeIdx].uniqName;
    for (const auto& origin : aux.getRelOrigins()) {
      if (origin.mergedElementIdx == eventEdgeIdx &&
          !origin.originalUniqueName.empty()) {
        anchorUniqueName = origin.originalUniqueName;
        break;
      }
    }
    if (anchorUniqueName.empty()) {
      continue;
    }

    auto occurrence = std::make_unique<AnchoredRuntime::OccurrencePlan>();
    occurrence->requiresOwnership = sharesPhysicalEventWithAnotherOccurrence;
    for (const auto& bucket : kBuckets) {
      auto compiled = planner->compileAnchoredMatchPlan(
          aux.getSourceQuery(), anchorUniqueName, bucket.estimatedRows);
      if (!compiled) {
        VLOG(1) << "Anchored FILL compile skipped for " << target_name_
                << " occurrence " << eventEdgeIdx << " bucket "
                << bucket.estimatedRows << ": "
                << compiled.error().ToString();
        continue;
      }
      // A disconnected component would introduce a batch-independent full
      // scan. It remains correct on the legacy path but does not satisfy the
      // proportional-maintenance contract.
      if (PhysicalPlanContainsScan(compiled->physicalPlan)) {
        VLOG(1) << "Anchored FILL compile rejected a plan containing Scan for "
                << target_name_ << " occurrence " << eventEdgeIdx;
        occurrence->variants.clear();
        break;
      }

      std::vector<int32_t> nodeAliases(pattern_ir_.nodesInfo.size(), -1);
      for (size_t nodePos = 0; nodePos < pattern_ir_.nodesInfo.size();
           ++nodePos) {
        auto findAlias = [&](const std::string& uniqueName) {
          auto it = compiled->nodeAliasIds.find(uniqueName);
          if (it != compiled->nodeAliasIds.end() &&
              it->second !=
                  std::numeric_limits<common::alias_id_t>::max()) {
            nodeAliases[nodePos] = static_cast<int32_t>(it->second);
          }
        };
        findAlias(pattern_ir_.nodesInfo[nodePos].uniqName);
        if (nodeAliases[nodePos] < 0) {
          for (const auto& origin : aux.getNodeOrigins()) {
            if (origin.mergedElementIdx == nodePos) {
              findAlias(origin.originalUniqueName);
            }
          }
        }
      }
      // The optimizer may fuse anonymous intermediate nodes out of the plan.
      // Aggregated (ownership-free) variants only need the target key nodes;
      // ownership variants need the complete binding for per-derivation
      // identity and therefore stay strict here (they keep falling back to
      // the legacy matcher when a fusion removed an occurrence).
      auto keyNodeMissing = [&]() {
        if (anchor_src_pos_ != UINT32_MAX) {
          return nodeAliases[anchor_src_pos_] < 0 ||
                 nodeAliases[anchor_dst_pos_] < 0;
        }
        return nodeAliases[anchor_pos_] < 0;
      };
      if (keyNodeMissing() ||
          (occurrence->requiresOwnership &&
           std::any_of(nodeAliases.begin(), nodeAliases.end(),
                       [](int32_t alias) { return alias < 0; }))) {
        VLOG(1) << "Anchored FILL compile did not expose the required pattern "
                   "nodes for "
                << target_name_ << " occurrence " << eventEdgeIdx;
        occurrence->variants.clear();
        break;
      }

      std::vector<int32_t> relAliases(pattern_ir_.relsInfo.size(), -1);
      for (size_t relPos = 0; relPos < pattern_ir_.relsInfo.size(); ++relPos) {
        auto findAlias = [&](const std::string& uniqueName) {
          auto it = compiled->relAliasIds.find(uniqueName);
          if (it != compiled->relAliasIds.end() &&
              it->second !=
                  std::numeric_limits<common::alias_id_t>::max()) {
            relAliases[relPos] = static_cast<int32_t>(it->second);
          }
        };
        findAlias(pattern_ir_.relsInfo[relPos].uniqName);
        if (relAliases[relPos] < 0) {
          for (const auto& origin : aux.getRelOrigins()) {
            if (origin.mergedElementIdx == relPos) {
              findAlias(origin.originalUniqueName);
            }
          }
        }
      }
      if (relAliases[eventEdgeIdx] < 0 ||
          (occurrence->requiresOwnership &&
           std::any_of(relAliases.begin(), relAliases.end(),
                       [](int32_t alias) { return alias < 0; }))) {
        {
          std::ostringstream missingRels;
          for (size_t relPos = 0; relPos < relAliases.size(); ++relPos) {
            if (relAliases[relPos] < 0) {
              missingRels << " rel[" << relPos << "]="
                          << pattern_ir_.relsInfo[relPos].uniqName;
            }
          }
          VLOG(1) << "Anchored FILL compile did not expose the required "
                     "relationship occurrences for "
                  << target_name_ << " occurrence " << eventEdgeIdx
                  << missingRels.str();
        }
        occurrence->variants.clear();
        break;
      }

      const auto eventSrcAlias = nodeAliases[traversal.eventSrcNodePos];
      const auto eventDstAlias = nodeAliases[traversal.eventDstNodePos];
      const auto eventRelAlias = relAliases[eventEdgeIdx];
      execution::ContextMeta inputMeta;
      inputMeta.set(eventSrcAlias, DataType::VERTEX);
      inputMeta.set(eventDstAlias, DataType::VERTEX);
      inputMeta.set(eventRelAlias, DataType::EDGE);

      physical::PhysicalPlan markedPlan;
      markedPlan.set_plan_id(compiled->physicalPlan.plan_id());
      markedPlan.mutable_flag()->CopyFrom(compiled->physicalPlan.flag());
      auto markerPhysical = markedPlan.add_plan();
      auto marker = markerPhysical->mutable_opr()->mutable_maintenance_event_input();
      marker->set_event_src_alias(eventSrcAlias);
      marker->set_event_dst_alias(eventDstAlias);
      marker->set_event_rel_alias(eventRelAlias);
      marker->set_relation_occurrence(static_cast<uint32_t>(eventEdgeIdx));
      marker->set_logical_incoming(
          pattern_ir_.relsInfo[eventEdgeIdx].edgeType ==
          common::EdgeType::INCOMING);
      const auto& eventHopForMarker = path_edges_[eventEdgeIdx];
      if (eventHopForMarker.physical_label_pairs.size() == 1) {
        marker->set_physical_src_label(
            eventHopForMarker.physical_label_pairs.front().first);
        marker->set_physical_dst_label(
            eventHopForMarker.physical_label_pairs.front().second);
        marker->set_physical_edge_label(traversal.edgeLabel);
      } else {
        marker->set_physical_src_label(std::numeric_limits<uint32_t>::max());
        marker->set_physical_dst_label(std::numeric_limits<uint32_t>::max());
        marker->set_physical_edge_label(std::numeric_limits<uint32_t>::max());
      }
      for (const auto& opr : compiled->physicalPlan.plan()) {
        markedPlan.add_plan()->CopyFrom(opr);
      }
      compiled->physicalPlan = std::move(markedPlan);

      // Phase E: append the contribution Project + GroupBy to single-label
      // occurrence pipelines. Repeated labels keep complete derivations so the
      // existing cross-occurrence deduplication remains the final authority.
      // The pushed plan is parsed once per batch bucket, so compile cost stays
      // out of the measured maintenance callback.
      std::vector<int32_t> partialAliases;
      std::array<int32_t, 2> keyAliases{-1, -1};
      int32_t keyColumnCount = 0;
      bool aggregated = false;
      bool degreeFastPath = false;
      bool anchorIsEventSrc = false;
      int aggregationBoundary = -1;
      // Degree-count shortcut: two nodes, one relationship occurrence, no
      // MATCH-WHERE, only constant-contribution COUNT columns (including
      // hidden group counts) on a NODE target, one physical
      // event table. One event edge contributes exactly ±1 to its anchor
      // endpoint, matching the engine's own fused COUNT build path.
      if (!aggregate_columns_.empty() && !pushdownDisabled &&
          !occurrence->requiresOwnership) {
        (void)traversal.eventEdgeIdx;  // degree-count shape below re-reads the event rel
        const bool degreeCountShape =
            !occurrence->requiresOwnership &&
            pattern_ir_.nodesInfo.size() == 2 &&
            pattern_ir_.relsInfo.size() == 1 && predicate_expr_ == nullptr &&
            std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                        [](const auto& column) {
                          return column.funcType == AggregateFuncType::kCount &&
                                 column.astExpr == nullptr &&
                                 !column.isFinalizer &&
                                 column.targetPropId >= 0 &&
                                 column.targetType == DataTypeId::kInt64;
                        }) &&
            anchor_src_pos_ == UINT32_MAX &&
            path_edges_[traversal.eventEdgeIdx].physical_label_pairs.size() ==
                1 &&
            (anchor_pos_ == traversal.eventSrcNodePos ||
             anchor_pos_ == traversal.eventDstNodePos);
        std::vector<uint32_t> keyPositions;
        bool nodeTarget = false;
        if (anchor_src_pos_ == UINT32_MAX) {
          nodeTarget = true;
          keyPositions.push_back(anchor_pos_);
        } else {
          keyPositions.push_back(anchor_src_pos_);
          keyPositions.push_back(anchor_dst_pos_);
        }
        keyColumnCount = static_cast<int32_t>(keyPositions.size());
        if (degreeCountShape) {
          degreeFastPath = true;
          anchorIsEventSrc = (anchor_pos_ == traversal.eventSrcNodePos);
          keyColumnCount = 1;
          VLOG(1) << "Anchored FILL degree-count shortcut enabled for "
                  << target_name_ << " occurrence " << eventEdgeIdx;
        } else {
          aggregationBoundary = compiled->physicalPlan.plan_size();
          aggregated = AppendContributionAggregation(
              compiled->physicalPlan, aggregate_columns_, nodeAliases,
              relAliases, keyPositions, nodeTarget, partialAliases,
              keyAliases);
          if (aggregated) {
            VLOG(1) << "Anchored FILL pushdown enabled for " << target_name_
                    << " occurrence "
                    << eventEdgeIdx;
          } else {
            aggregationBoundary = -1;
          }
        }
      }

      using ParsedOwnershipPipeline =
          std::pair<execution::Pipeline,
                    std::shared_ptr<AnchoredOwnershipFilterState>>;
      auto parsePipeline = [&](const execution::ContextMeta& pipelineInputMeta)
          -> std::optional<ParsedOwnershipPipeline> {
        if (!aggregated || !occurrence->requiresOwnership) {
          auto parsed = execution::PlanParser::get()
                            .parse_execute_pipeline_with_meta(
                                schema, pipelineInputMeta,
                                compiled->physicalPlan);
          if (!parsed) {
            VLOG(1) << "Anchored FILL physical pipeline parse failed for "
                    << target_name_ << " occurrence " << eventEdgeIdx << ": "
                    << parsed.error().ToString();
            return std::nullopt;
          }
          return ParsedOwnershipPipeline{std::move(parsed->first), nullptr};
        }

        // Parse MATCH and aggregation separately so the ordinary parser's
        // fused operators cannot cross the ownership boundary. The injected
        // filter then becomes a real pipeline stage immediately before the
        // contribution Project + partial GroupBy.
        const int planSize = compiled->physicalPlan.plan_size();
        if (aggregationBoundary < 0 || aggregationBoundary + 2 != planSize) {
          VLOG(1) << "Anchored FILL has an invalid ownership aggregation "
                     "boundary for "
                  << target_name_ << " occurrence " << eventEdgeIdx;
          return std::nullopt;
        }
        physical::PhysicalPlan matchPlan;
        matchPlan.CopyFrom(compiled->physicalPlan);
        matchPlan.mutable_plan()->DeleteSubrange(aggregationBoundary,
                                                 planSize - aggregationBoundary);
        physical::PhysicalPlan aggregationPlan;
        aggregationPlan.CopyFrom(compiled->physicalPlan);
        aggregationPlan.mutable_plan()->DeleteSubrange(0,
                                                       aggregationBoundary);

        auto matchParsed =
            execution::PlanParser::get().parse_execute_pipeline_with_meta(
                schema, pipelineInputMeta, matchPlan);
        if (!matchParsed) {
          VLOG(1) << "Anchored FILL ownership MATCH pipeline parse failed for "
                  << target_name_ << " occurrence " << eventEdgeIdx << ": "
                  << matchParsed.error().ToString();
          return std::nullopt;
        }
        auto aggregationParsed =
            execution::PlanParser::get().parse_execute_pipeline_with_meta(
                schema, matchParsed->second, aggregationPlan);
        if (!aggregationParsed) {
          VLOG(1)
              << "Anchored FILL ownership aggregation pipeline parse failed "
                 "for "
              << target_name_ << " occurrence " << eventEdgeIdx << ": "
              << aggregationParsed.error().ToString();
          return std::nullopt;
        }

        auto state = std::make_shared<AnchoredOwnershipFilterState>();
        matchParsed->first.AppendOperator(
            std::make_unique<AnchoredOwnershipFilterOpr>(
                target_name_, eventEdgeIdx, nodeAliases, relAliases, state));
        matchParsed->first.AppendPipeline(std::move(aggregationParsed->first));
        return ParsedOwnershipPipeline{std::move(matchParsed->first),
                                       std::move(state)};
      };

      auto parsed = parsePipeline(inputMeta);
      if (!parsed.has_value()) {
        occurrence->variants.clear();
        break;
      }
      auto variant = std::make_unique<AnchoredRuntime::Variant>(
          bucket.maxRows, eventSrcAlias, eventDstAlias, eventRelAlias,
          nodeAliases, relAliases,
          std::move(inputMeta), std::move(parsed->first));
      variant->ownershipState = std::move(parsed->second);
      variant->inputContract = variant->pipeline.GetMaintenanceInputContract();
      variant->aggregated = aggregated;
      {
        bool distinctRelLabels = true;
        std::set<label_t> relLabels;
        for (size_t rel = 0; rel < pattern_ir_.relsInfo.size(); ++rel)
          if (pattern_ir_.relsInfo[rel].relType != common::QueryRelType::NON_RECURSIVE ||
              rel >= path_edges_.size() || !relLabels.insert(path_edges_[rel].edge_label).second)
            distinctRelLabels = false;
        variant->edgeIdentityUnobserved = aggregated && !occurrence->requiresOwnership &&
            variant->ownershipState == nullptr && predicate_expr_ == nullptr &&
            path_edges_.size() == pattern_ir_.relsInfo.size() && distinctRelLabels;
      }
      variant->degreeFastPath = degreeFastPath;
      variant->anchorIsEventSrc = anchorIsEventSrc;
      variant->partialAliases = std::move(partialAliases);
      variant->keyColumnCount = (aggregated || degreeFastPath)
                                    ? keyColumnCount
                                    : 0;
      variant->keyAliases[0] = keyAliases[0];
      variant->keyAliases[1] = keyAliases[1];
      if (aggregated && max_maintenance_workers_ > 1) {
        // One extra instance per worker thread for the parallel batch
        // dispatch. Parsing happens at registration, outside the measured
        // maintenance callback.
        variant->workerPipelines.reserve(max_maintenance_workers_ - 1);
        variant->workerOwnershipStates.reserve(max_maintenance_workers_ - 1);
        for (size_t w = 1; w < max_maintenance_workers_; ++w) {
          auto workerParsed = parsePipeline(variant->inputMeta);
          if (!workerParsed.has_value()) {
            VLOG(1) << "Anchored FILL worker pipeline construction failed for "
                    << target_name_ << " occurrence " << eventEdgeIdx;
            variant->workerPipelines.clear();
            variant->workerOwnershipStates.clear();
            break;
          }
          variant->workerPipelines.push_back(std::move(workerParsed->first));
          variant->workerOwnershipStates.push_back(
              std::move(workerParsed->second));
        }
      }
      occurrence->variants.push_back(std::move(variant));
    }

    if (!occurrence->variants.empty()) {
      runtime->occurrences[planIdx] = std::move(occurrence);
      ++compiledOccurrences;
    }
  }

  // Ownership is only sound when every occurrence that can receive the same
  // physical label has an identity-producing plan. Avoid mixing an owned
  // pipeline result with an endpoint-only legacy result.
  for (const auto& plan : traversal_plans_) {
    const auto label = plan.edgeLabel;
    const auto occurrence = plan.eventEdgeIdx;
    const bool hasRepeatedOccurrence = std::any_of(
        traversal_plans_.begin(), traversal_plans_.end(),
        [label, occurrence](const auto& candidate) {
          return candidate.edgeLabel == label &&
                 candidate.eventEdgeIdx != occurrence;
        });
    if (!hasRepeatedOccurrence)
      continue;
    bool complete = true;
    for (size_t i = 0; i < traversal_plans_.size(); ++i) {
      if (traversal_plans_[i].edgeLabel == label &&
          traversal_plans_[i].eventEdgeIdx != occurrence &&
          runtime->occurrences[i] == nullptr) {
        complete = false;
        break;
      }
    }
    if (!complete) {
      for (size_t i = 0; i < traversal_plans_.size(); ++i) {
        if (traversal_plans_[i].edgeLabel == label &&
            traversal_plans_[i].eventEdgeIdx != occurrence &&
            runtime->occurrences[i] != nullptr) {
          runtime->occurrences[i].reset();
          --compiledOccurrences;
        }
      }
    }
  }

  if (compiledOccurrences != 0) {
    LOG(INFO) << "PatternMaterializedIndex: cached anchored pipelines for "
              << target_name_ << ", occurrences=" << compiledOccurrences;
    anchored_runtime_ = std::move(runtime);
  }
}

bool PatternMaterializedIndex::CanUseUnsortedNodeBatch(
    label_t edge_label, size_t batch_size) const {
  // The direct two-hop COUNT kernel consumes event order independently of
  // any compiled pipeline's input contract. Do not copy/sort its event rows.
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE) &&
      pattern_ir_.nodesInfo.size() == 3 && pattern_ir_.relsInfo.size() == 2 &&
      path_edges_.size() == 2 && !predicate_expr_ && !grouped_count_node_pos_ &&
      !distinct_count_node_pos_ && !aggregate_columns_.empty() &&
      !neug::fill::env(neug::fill::Flag::DisableDirectedTwoHopCount) &&
      std::all_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
                  [](const auto& rel) {
                    return rel.relType == common::QueryRelType::NON_RECURSIVE &&
                           rel.edgeType != common::EdgeType::UNDIRECTED &&
                           rel.srcNodeIdx != rel.dstNodeIdx;
                  }) &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& col) {
                    return col.funcType == AggregateFuncType::kCount &&
                           !col.astExpr && !col.isFinalizer &&
                           col.targetPropId >= 0 &&
                           col.targetType == DataTypeId::kInt64;
                  })) {
    size_t matches = 0;
    for (const auto& hop : path_edges_)
      matches += std::find(hop.edge_labels.begin(), hop.edge_labels.end(), edge_label) != hop.edge_labels.end();
    if (matches == 1) return true;
  }
  // The factored delta groups by middle VID and never depends on input order.
  // Use the same eligibility proof as its evaluator, including hidden counts.
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE) &&
      pattern_ir_.relsInfo.size() == 2 &&
      pattern_ir_.relsInfo[0].edgeType == common::EdgeType::UNDIRECTED &&
      pattern_ir_.relsInfo[1].edgeType == common::EdgeType::UNDIRECTED &&
      !predicate_expr_ && !grouped_count_node_pos_ &&
      !distinct_count_node_pos_ &&
      !neug::fill::env(neug::fill::Flag::DisableFactorizedTwoHopCount) &&
      UndirectedTwoHopCountShape(pattern_ir_, path_edges_, node_all_labels_,
                                 aggregate_columns_, anchor_pos_))
    return true;
  if (anchored_runtime_ == nullptr ||
      fill_type_ != static_cast<uint8_t>(FillEntryType::NODE)) {
    return false;
  }
  const bool integerCounts =
      !aggregate_columns_.empty() &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& column) {
                    return column.funcType == AggregateFuncType::kCount &&
                           column.targetType == DataTypeId::kInt64 &&
                           !column.isFinalizer;
                  });
  bool matched = false;
  for (size_t planIdx = 0; planIdx < traversal_plans_.size(); ++planIdx) {
    if (traversal_plans_[planIdx].edgeLabel != edge_label) {
      continue;
    }
    matched = true;
    if (planIdx >= anchored_runtime_->occurrences.size() ||
        anchored_runtime_->occurrences[planIdx] == nullptr) {
      return false;
    }
    const auto& occurrence = *anchored_runtime_->occurrences[planIdx];
    const AnchoredRuntime::Variant* variant = nullptr;
    for (const auto& candidate : occurrence.variants) {
      if (candidate && batch_size <= candidate->maxBatchRows) {
        variant = candidate.get();
        break;
      }
    }
    if (variant == nullptr ||
        variant->disabled.load(std::memory_order_relaxed)) {
      return false;
    }
    if (variant->degreeFastPath) {
      continue;
    }
    if (!integerCounts || occurrence.requiresOwnership ||
        !variant->aggregated || !variant->inputContract) {
      return false;
    }
    const auto& contract = *variant->inputContract;
    if (!contract.emits_aggregated_delta || contract.needs_edge_identity ||
        contract.needs_edge_properties) {
      return false;
    }
    // Integer COUNT deltas are independent of event order. Consume the
    // original batch instead of copying and sorting every EdgeChange for
    // the pipeline's optional locality preference.
  }
  return matched;
}

std::optional<std::vector<PatternMaterializedIndex::Derivation>>
PatternMaterializedIndex::MatchAnchoredBatchWithPipeline(
    PropertyGraph& graph, timestamp_t ts, size_t planIdx,
    const EdgeChangeBatch& changes) {
  if (changes.empty()) {
    return std::vector<Derivation>{};
  }
  if (anchored_runtime_ == nullptr ||
      planIdx >= anchored_runtime_->occurrences.size() ||
      anchored_runtime_->occurrences[planIdx] == nullptr) {
    return std::nullopt;
  }

  auto& occurrence = *anchored_runtime_->occurrences[planIdx];
  const auto& eventTable = changes.front().identity;
  const auto& eventHop = path_edges_[traversal_plans_[planIdx].eventEdgeIdx];
  const bool tableMatches = std::any_of(
      eventHop.physical_label_pairs.begin(),
      eventHop.physical_label_pairs.end(), [&](const auto& labels) {
        return labels.first == eventTable.srcLabel &&
               labels.second == eventTable.dstLabel;
      });
  if (!tableMatches) {
    return std::vector<Derivation>{};
  }
  const bool hasPhysicalEvents = std::all_of(
      changes.begin(), changes.end(), [&](const EdgeChange& change) {
        const auto& edge = change.identity;
        return edge.valid() && edge.edgeLabel == eventTable.edgeLabel &&
               edge.srcLabel == eventTable.srcLabel &&
               edge.dstLabel == eventTable.dstLabel &&
               change.kind == changes.front().kind;
      });
  if (occurrence.requiresOwnership && !hasPhysicalEvents) {
    return std::nullopt;
  }
  AnchoredRuntime::Variant* variant = nullptr;
  for (const auto& candidate : occurrence.variants) {
    if (changes.size() <= candidate->maxBatchRows) {
      variant = candidate.get();
      break;
    }
  }
  if (variant == nullptr || variant->aggregated) {
    // An aggregated variant no longer exposes node/relationship columns; the
    // aggregated entry point consumes it.
    return std::nullopt;
  }

  const auto& traversal = traversal_plans_[planIdx];
  const auto& rel = pattern_ir_.relsInfo[traversal.eventEdgeIdx];
  label_t logicalSrcLabel = eventTable.srcLabel;
  label_t logicalDstLabel = eventTable.dstLabel;
  if (rel.edgeType == common::EdgeType::INCOMING) {
    std::swap(logicalSrcLabel, logicalDstLabel);
  }

  execution::MSVertexColumnBuilder eventSrcBuilder(logicalSrcLabel);
  execution::MSVertexColumnBuilder eventDstBuilder(logicalDstLabel);
  execution::SDSLEdgeColumnBuilder eventRelBuilder(
      execution::Direction::kOut,
      execution::LabelTriplet{eventTable.srcLabel, eventTable.dstLabel,
                              traversal.edgeLabel});
  eventSrcBuilder.reserve(changes.size());
  eventDstBuilder.reserve(changes.size());
  eventRelBuilder.reserve(changes.size());
  for (const auto& change : changes) {
    const auto& edge = change.identity;
    if (rel.edgeType == common::EdgeType::INCOMING) {
      eventSrcBuilder.push_back_vertex({edge.dstLabel, edge.dst});
      eventDstBuilder.push_back_vertex({edge.srcLabel, edge.src});
    } else {
      eventSrcBuilder.push_back_vertex({edge.srcLabel, edge.src});
      eventDstBuilder.push_back_vertex({edge.dstLabel, edge.dst});
    }
    eventRelBuilder.push_back_opt(edge.src, edge.dst, change.propertyData,
                                  edge.oeOffset, edge.ieOffset);
  }

  execution::Context input;
  input.set(variant->eventSrcAlias, eventSrcBuilder.finish());
  if (variant->eventDstAlias != variant->eventSrcAlias) {
    input.set(variant->eventDstAlias, eventDstBuilder.finish());
  }
  input.set(variant->eventRelAlias, eventRelBuilder.finish());

  StorageReadInterface reader(graph, ts);
  auto params = MakeFillMaintenancePipelineParams();
  std::lock_guard<std::mutex> lock(variant->executeMutex);
  if (variant->disabled) {
    return std::nullopt;
  }
  auto output = variant->pipeline.Execute(reader, std::move(input), params,
                                          /*timer=*/nullptr);
  if (!output) {
    variant->disabled = true;
    LOG(WARNING) << "Anchored FILL pipeline failed for " << target_name_
                 << "; disabling this bucket and falling back: "
                 << output.error().ToString();
    return std::nullopt;
  }

  std::vector<std::shared_ptr<execution::IVertexColumn>> nodeColumns;
  nodeColumns.reserve(variant->nodeAliases.size());
  for (int32_t alias : variant->nodeAliases) {
    auto column = std::dynamic_pointer_cast<execution::IVertexColumn>(
        output->get(alias));
    if (column == nullptr || column->size() != output->row_num()) {
      variant->disabled = true;
      LOG(WARNING) << "Anchored FILL pipeline returned an invalid node column "
                      "for "
                   << target_name_ << "; falling back";
      return std::nullopt;
    }
    nodeColumns.push_back(std::move(column));
  }

  std::vector<std::shared_ptr<execution::IEdgeColumn>> relColumns;
  relColumns.reserve(variant->relAliases.size());
  for (int32_t alias : variant->relAliases) {
    auto column = std::dynamic_pointer_cast<execution::IEdgeColumn>(
        output->get(alias));
    if (column == nullptr || column->size() != output->row_num()) {
      variant->disabled = true;
      LOG(WARNING) << "Anchored FILL pipeline returned an invalid relationship "
                      "column for "
                   << target_name_ << "; falling back";
      return std::nullopt;
    }
    relColumns.push_back(std::move(column));
  }

  std::map<PhysicalEdgeIdentity, uint64_t> changedEdges;
  if (hasPhysicalEvents) {
    for (const auto& change : changes) {
      auto [it, inserted] =
          changedEdges.emplace(change.identity, change.eventId);
      if (!inserted) {
        it->second = std::min(it->second, change.eventId);
      }
    }
  }

  std::vector<Derivation> derivations;
  derivations.reserve(output->row_num());
  for (size_t row = 0; row < output->row_num(); ++row) {
    Derivation derivation;
    derivation.nodeVids.resize(nodeColumns.size(), kInvalidVid);
    derivation.nodeLabels.resize(nodeColumns.size(),
                                 std::numeric_limits<label_t>::max());
    for (size_t nodePos = 0; nodePos < nodeColumns.size(); ++nodePos) {
      const auto vertex = nodeColumns[nodePos]->get_vertex(row);
      derivation.nodeVids[nodePos] = vertex.vid();
      derivation.nodeLabels[nodePos] = vertex.label();
    }
    derivation.relationIdentities.reserve(relColumns.size());
    bool identitiesComplete = true;
    for (const auto& column : relColumns) {
      auto identity =
          ResolvePhysicalEdgeIdentity(graph, ts, column->get_edge(row));
      if (!identity.has_value()) {
        identitiesComplete = false;
        break;
      }
      derivation.relationIdentities.push_back(*identity);
    }
    if (!identitiesComplete) {
      variant->disabled = true;
      LOG(WARNING) << "Anchored FILL could not resolve a physical relationship "
                      "identity for "
                   << target_name_ << "; falling back";
      return std::nullopt;
    }

    if (hasPhysicalEvents) {
      const auto current = changedEdges.find(
          derivation.relationIdentities[traversal.eventEdgeIdx]);
      if (current == changedEdges.end()) {
        variant->disabled = true;
        LOG(WARNING) << "Anchored FILL output lost its event relationship for "
                     << target_name_ << "; falling back";
        return std::nullopt;
      }
      std::pair<uint64_t, size_t> owner{current->second,
                                        traversal.eventEdgeIdx};
      for (size_t relPos = 0;
           relPos < derivation.relationIdentities.size(); ++relPos) {
        auto changed = changedEdges.find(derivation.relationIdentities[relPos]);
        if (changed != changedEdges.end()) {
          owner = std::min(owner, std::pair<uint64_t, size_t>{changed->second,
                                                              relPos});
        }
      }
      if (owner != std::pair<uint64_t, size_t>{current->second,
                                               traversal.eventEdgeIdx}) {
        continue;
      }
    }
    derivations.push_back(std::move(derivation));
  }
  deduplicateDerivations(derivations);
  return derivations;
}

// Execute one aggregated pipeline slice over changes[0..numChanges) with the
// given pipeline instance. Callers own the locking: the serial path holds the
// variant mutex, while parallel dispatch gives every slice a dedicated
// instance (at most one thread at a time per instance). Emits one partial
// aggregate row per distinct target key of the slice.
std::optional<std::vector<AggregatedTargetRow>> ExecuteAggregatedSlice(
    PropertyGraph& graph, timestamp_t ts, const EdgeChange* changes,
    size_t numChanges, const std::string& targetName,
    const common::PatternIR& patternIr, const CompiledTraversalPlan& traversal,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns,
    int32_t eventSrcAlias, int32_t eventDstAlias, int32_t eventRelAlias,
    int32_t keyColumnCount, const int32_t* keyAliases,
    const std::vector<int32_t>& partialAliases,
    const std::optional<execution::MaintenanceInputContract>& inputContract,
    std::atomic<bool>& disabled, execution::Pipeline& pipeline,
    std::vector<int64_t>* denseCounts = nullptr) {
  const auto inputStarted = FillMaintenanceProfileEnabled()
                                ? std::chrono::steady_clock::now()
                                : std::chrono::steady_clock::time_point{};
  const auto& eventTable = changes[0].identity;
  const auto& rel = patternIr.relsInfo[traversal.eventEdgeIdx];
  label_t logicalSrcLabel = eventTable.srcLabel;
  label_t logicalDstLabel = eventTable.dstLabel;
  if (rel.edgeType == common::EdgeType::INCOMING) {
    std::swap(logicalSrcLabel, logicalDstLabel);
  }

  const auto contract =
      inputContract.value_or(execution::MaintenanceInputContract{});
  std::optional<execution::MSVertexColumnBuilder> eventSrcBuilder;
  std::optional<execution::MSVertexColumnBuilder> eventDstBuilder;
  std::optional<execution::SDSLEdgeColumnBuilder> eventRelBuilder;
  if (contract.needs_event_src) {
    eventSrcBuilder.emplace(logicalSrcLabel);
    eventSrcBuilder->reserve(numChanges);
  }
  if (contract.needs_event_dst) {
    eventDstBuilder.emplace(logicalDstLabel);
    eventDstBuilder->reserve(numChanges);
  }
  if (contract.needs_event_rel) {
    eventRelBuilder.emplace(
        execution::Direction::kOut,
        execution::LabelTriplet{eventTable.srcLabel, eventTable.dstLabel,
                                traversal.edgeLabel});
    eventRelBuilder->reserve(numChanges);
  }
  const bool compactEventVertices = inputContract && contract.emits_aggregated_delta &&
      !contract.needs_event_rel && rel.edgeType != common::EdgeType::UNDIRECTED;
  if (compactEventVertices) {
    // Fused COUNT contracts consume homogeneous physical-table batches.
    // Hoist optional-column and label dispatch out of their hot input loop.
    const bool incoming = rel.edgeType == common::EdgeType::INCOMING;
    if (eventSrcBuilder && eventDstBuilder) {
      for (size_t i = 0; i < numChanges; ++i) {
        const auto& e = changes[i].identity;
        eventSrcBuilder->push_back_opt(incoming ? e.dst : e.src);
        eventDstBuilder->push_back_opt(incoming ? e.src : e.dst);
      }
    } else if (eventSrcBuilder) {
      for (size_t i = 0; i < numChanges; ++i)
        eventSrcBuilder->push_back_opt(incoming ? changes[i].identity.dst : changes[i].identity.src);
    } else if (eventDstBuilder) {
      for (size_t i = 0; i < numChanges; ++i)
        eventDstBuilder->push_back_opt(incoming ? changes[i].identity.src : changes[i].identity.dst);
    }
  } else for (size_t i = 0; i < numChanges; ++i) {
    const auto& change = changes[i];
    const auto& edge = change.identity;
    if (rel.edgeType == common::EdgeType::INCOMING) {
      if (eventSrcBuilder.has_value()) {
        eventSrcBuilder->push_back_vertex({edge.dstLabel, edge.dst});
      }
      if (eventDstBuilder.has_value()) {
        eventDstBuilder->push_back_vertex({edge.srcLabel, edge.src});
      }
    } else {
      if (eventSrcBuilder.has_value()) {
        eventSrcBuilder->push_back_vertex({edge.srcLabel, edge.src});
      }
      if (eventDstBuilder.has_value()) {
        eventDstBuilder->push_back_vertex({edge.dstLabel, edge.dst});
      }
    }
    if (eventRelBuilder.has_value()) {
      eventRelBuilder->push_back_opt(edge.src, edge.dst,
                                     contract.needs_edge_properties
                                         ? change.propertyData
                                         : nullptr,
                                     edge.oeOffset, edge.ieOffset);
    }
  }

  execution::Context input;
  if (eventSrcBuilder.has_value()) {
    input.set(eventSrcAlias, eventSrcBuilder->finish());
  }
  if (eventDstBuilder.has_value() && eventDstAlias != eventSrcAlias) {
    input.set(eventDstAlias, eventDstBuilder->finish());
  } else if (eventDstBuilder.has_value()) {
    input.set(eventDstAlias, eventDstBuilder->finish());
  }
  if (eventRelBuilder.has_value()) {
    input.set(eventRelAlias, eventRelBuilder->finish());
  }

  StorageReadInterface reader(graph, ts);
  // Maintenance batches are much smaller than a full FILL build and the
  // terminal GroupBy often has no compression to amortize (1:1 event→target).
  // Measured on bi5 SF10: passing the build-time parallel GroupBy switch
  // costs ~30% at 1% batches. Each slice keeps its own serial pipeline; the
  // batch-level parallelism comes from slicing across worker instances.
  auto params = MakeFillMaintenancePipelineParams();
  const bool profile = FillMaintenanceProfileEnabled();
  const auto match_start =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};
  if (disabled.load(std::memory_order_relaxed)) {
    return std::nullopt;
  }
  auto output = pipeline.Execute(reader, std::move(input), params,
                                 /*timer=*/nullptr);
  const auto outputReady = profile ? std::chrono::steady_clock::now()
                                   : std::chrono::steady_clock::time_point{};
  if (!output) {
    disabled.store(true, std::memory_order_relaxed);
    LOG(WARNING) << "Anchored FILL aggregated pipeline failed for "
                 << targetName
                 << "; disabling this bucket and falling back: "
                 << output.error().ToString();
    return std::nullopt;
  }

  const auto rowCount = output->row_num();
  std::vector<std::shared_ptr<execution::IVertexColumn>> keyColumns;
  keyColumns.reserve(keyColumnCount);
  for (int32_t ki = 0; ki < keyColumnCount; ++ki) {
    auto column = std::dynamic_pointer_cast<execution::IVertexColumn>(
        output->get(keyAliases[ki]));
    if (column == nullptr || column->size() != rowCount) {
      disabled.store(true, std::memory_order_relaxed);
      LOG(WARNING) << "Anchored FILL aggregated pipeline returned an invalid "
                      "target key column for "
                   << targetName << "; falling back";
      return std::nullopt;
    }
    keyColumns.push_back(std::move(column));
  }
  std::vector<std::shared_ptr<execution::IContextColumn>> partialColumns(
      columns.size());
  for (size_t ci = 0; ci < columns.size(); ++ci) {
    if (partialAliases[ci] < 0) {
      continue;
    }
    auto column = output->get(partialAliases[ci]);
    if (column == nullptr || column->size() != rowCount) {
      disabled.store(true, std::memory_order_relaxed);
      LOG(WARNING) << "Anchored FILL aggregated pipeline returned an invalid "
                      "partial column for "
                   << targetName << "; falling back";
      return std::nullopt;
    }
    partialColumns[ci] = std::move(column);
  }
  std::shared_ptr<execution::ValueColumn<int64_t>> singleInt64Partial;
  const bool singleInt64Aggregate =
      columns.size() == 1 && columns[0].targetType == DataTypeId::kInt64 &&
      partialColumns.size() == 1 && partialColumns[0] != nullptr;
  if (singleInt64Aggregate) {
    singleInt64Partial =
        std::dynamic_pointer_cast<execution::ValueColumn<int64_t>>(
            partialColumns[0]);
  }

  std::vector<AggregatedTargetRow> rows;
  if (denseCounts && (!singleInt64Partial || keyColumnCount != 1))
    return std::nullopt;
  if (!denseCounts)
    rows.reserve(rowCount);
  for (size_t row = 0; row < rowCount; ++row) {
    AggregatedTargetRow target;
    const auto src = keyColumns[0]->get_vertex(row);
    if (denseCounts) {
      if (singleInt64Partial->has_value(row)) {
        const auto delta = singleInt64Partial->get_value(row);
        auto& value = denseCounts->at(src.vid());
        if (delta < 0 || __builtin_add_overflow(value, delta, &value))
          THROW_RUNTIME_ERROR("Invalid or overflowing FILL count delta");
      }
      continue;
    }
    target.anchorSrc = src.vid();
    target.anchorSrcLabel = src.label();
    if (keyColumnCount == 2) {
      const auto dst = keyColumns[1]->get_vertex(row);
      target.anchorDst = dst.vid();
      target.anchorDstLabel = dst.label();
    }
    target.columnContribs.resize(columns.size());
    if (singleInt64Partial != nullptr) {
      if (singleInt64Partial->has_value(row)) {
        target.columnContribs[0] =
            Property::from_int64(singleInt64Partial->get_value(row));
      }
    } else {
      for (size_t ci = 0; ci < columns.size(); ++ci) {
        if (partialColumns[ci] == nullptr) {
          continue;
        }
        // A SUM over an all-null group yields NULL: no contribution, exactly
        // like the legacy per-derivation loop skipping kEmpty properties.
        if (!partialColumns[ci]->has_value(row)) {
          continue;
        }
        const auto value = partialColumns[ci]->get_elem(row);
        if (value.IsNull()) {
          continue;
        }
        target.columnContribs[ci] = execution::value_to_property(value);
      }
    }
    rows.push_back(std::move(target));
  }
  // Sorted by target key so parallel slice merging can use a k-way merge
  // instead of a serial hash-map accumulation.
  if (!contract.emits_aggregated_delta) {
    std::sort(
        rows.begin(), rows.end(),
        [](const AggregatedTargetRow& lhs, const AggregatedTargetRow& rhs) {
          if (lhs.anchorSrc != rhs.anchorSrc) {
            return lhs.anchorSrc < rhs.anchorSrc;
          }
          return lhs.anchorDst < rhs.anchorDst;
        });
  }
  if (profile) {
    const auto match_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - match_start)
            .count();
    g_fill_maintenance_profile.match_ns.fetch_add(
        match_ns, std::memory_order_relaxed);
    g_fill_maintenance_profile.pipeline_rows.fetch_add(
        rowCount, std::memory_order_relaxed);
    g_fill_maintenance_profile.batches.fetch_add(1,
                                                 std::memory_order_relaxed);
    LOG(INFO) << "FillMaintenanceProfile slice events=" << numChanges
              << " input_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     match_start - inputStarted)
                     .count()
              << " execute_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     outputReady - match_start)
                     .count()
              << " convert_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     std::chrono::steady_clock::now() - outputReady)
                     .count();
  }
  return rows;
}

// Defined below this helper (see the pairwise merge section).
std::vector<AggregatedTargetRow> MergeAggregatedRowsParallel(
    std::vector<std::vector<AggregatedTargetRow>> slices,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns);

// Degree-count shortcut mirroring the engine's fused COUNT build operator:
// for a two-node/single-occurrence, predicate-free, COUNT-only NODE FILL,
// every event edge contributes exactly ±1 (the sign is applied at writeback)
// to its anchor endpoint. Matching degenerates to a parallel per-slice
// endpoint histogram; the existing sorted merge sums per-key counts and the
// existing flush writes them back — no pipeline execution at all.
std::vector<AggregatedTargetRow> MatchDegreeCountFastPath(
    const EdgeChange* changes, size_t numChanges,
    const common::PatternIR& patternIr,
    const CompiledTraversalPlan& traversal,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns,
    bool anchorIsEventSrc, label_t anchorLabel, size_t anchorVertexCount,
    size_t maxWorkers) {
  const auto& rel = patternIr.relsInfo[traversal.eventEdgeIdx];
  const bool incoming = rel.edgeType == common::EdgeType::INCOMING;
  auto anchorVidOf = [&](const EdgeChange& change) -> vid_t {
    const auto& edge = change.identity;
    if (anchorIsEventSrc) {
      return incoming ? edge.dst : edge.src;
    }
    return incoming ? edge.src : edge.dst;
  };

  auto appendRow = [&](std::vector<AggregatedTargetRow>& rows, vid_t vid,
                       int64_t count) {
    AggregatedTargetRow row;
    row.anchorSrc = vid;
    // All eligible columns count the same mandatory MATCH witnesses,
    // including the hidden count used to detect disappearing groups.
    row.columnContribs.assign(columns.size(), Property::from_int64(count));
    rows.push_back(std::move(row));
  };

  const bool denseCounterAllowed =
      anchorVertexCount != 0 &&
      anchorVertexCount <=
          std::max<size_t>(numChanges * 8, static_cast<size_t>(1 << 20));
  if (rel.edgeType == common::EdgeType::UNDIRECTED) {
    // Either physical endpoint can bind the logical anchor. Same-label
    // edges contribute to both endpoints; a self-loop has two orientations,
    // just like the query executor's undirected expansion. Directed BI
    // counters continue through the existing single-endpoint path below.
    std::vector<int64_t> dense(denseCounterAllowed ? anchorVertexCount : 0, 0);
    phmap::flat_hash_map<vid_t, int64_t> sparse;
    std::vector<vid_t> touched;
    auto add = [&](vid_t vertex) {
      auto& count = denseCounterAllowed ? dense.at(vertex) : sparse[vertex];
      if (count == 0) touched.push_back(vertex);
      if (count == std::numeric_limits<int64_t>::max())
        THROW_RUNTIME_ERROR("Undirected degree COUNT overflow");
      ++count;
    };
    for (size_t i = 0; i < numChanges; ++i) {
      const auto& edge = changes[i].identity;
      if (edge.srcLabel == anchorLabel) add(edge.src);
      if (edge.dstLabel == anchorLabel) add(edge.dst);
    }
    std::sort(touched.begin(), touched.end());
    std::vector<AggregatedTargetRow> rows;
    rows.reserve(touched.size());
    for (auto vertex : touched)
      appendRow(rows, vertex, denseCounterAllowed ? dense[vertex] : sparse.at(vertex));
    return rows;
  }
  if (denseCounterAllowed) {
    std::vector<int64_t> counts(anchorVertexCount, 0);
    std::vector<vid_t> touched;
    touched.reserve(std::min(numChanges, anchorVertexCount));
    bool inRange = true;
    for (size_t i = 0; i < numChanges; ++i) {
      const vid_t vid = anchorVidOf(changes[i]);
      if (vid >= anchorVertexCount) {
        inRange = false;
        break;
      }
      if (counts[vid]++ == 0) {
        touched.push_back(vid);
      }
    }
    if (inRange) {
      std::sort(touched.begin(), touched.end());
      std::vector<AggregatedTargetRow> rows;
      rows.reserve(touched.size());
      for (const vid_t vid : touched) {
        appendRow(rows, vid, counts[vid]);
      }
      return rows;
    }
  }

  bool anchorSorted = true;
  vid_t prev = anchorVidOf(changes[0]);
  for (size_t i = 1; i < numChanges; ++i) {
    const vid_t cur = anchorVidOf(changes[i]);
    if (cur < prev) {
      anchorSorted = false;
      break;
    }
    prev = cur;
  }

  std::vector<AggregatedTargetRow> rows;
  if (anchorSorted) {
    rows.reserve(numChanges);
    vid_t current = anchorVidOf(changes[0]);
    int64_t count = 1;
    for (size_t i = 1; i < numChanges; ++i) {
      const vid_t vid = anchorVidOf(changes[i]);
      if (vid == current) {
        ++count;
      } else {
        appendRow(rows, current, count);
        current = vid;
        count = 1;
      }
    }
    appendRow(rows, current, count);
    return rows;
  }

  std::vector<vid_t> anchors(numChanges);
  constexpr size_t kMinEventsPerThread = 4096;
  const size_t threadCount = std::min<size_t>(
      maxWorkers,
      (numChanges + kMinEventsPerThread - 1) / kMinEventsPerThread);
  auto fillSlice = [&](size_t w) {
    const size_t begin = numChanges * w / threadCount;
    const size_t end = numChanges * (w + 1) / threadCount;
    for (size_t i = begin; i < end; ++i) {
      anchors[i] = anchorVidOf(changes[i]);
    }
  };
  std::vector<std::thread> workers;
  workers.reserve(threadCount - 1);
  for (size_t w = 1; w < threadCount; ++w) {
    workers.emplace_back(fillSlice, w);
  }
  fillSlice(0);
  for (auto& worker : workers) {
    worker.join();
  }

  std::sort(anchors.begin(), anchors.end());
  rows.reserve(anchors.size());
  vid_t current = anchors[0];
  int64_t count = 1;
  for (size_t i = 1; i < anchors.size(); ++i) {
    const vid_t vid = anchors[i];
    if (vid == current) {
      ++count;
    } else {
      appendRow(rows, current, count);
      current = vid;
      count = 1;
    }
  }
  appendRow(rows, current, count);
  return rows;
}

// Reduce compact NODE keys in disjoint VID ranges. Each partial row is read
// once, and workers never share an accumulator or repeatedly move Property
// objects through a merge tree. Large or sparse key domains keep the merge.
std::optional<std::vector<AggregatedTargetRow>> MergeCompactNodeInt64Rows(
    const std::vector<std::vector<AggregatedTargetRow>>& slices,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns) {
  if (slices.size() < 2 || columns.empty() || columns.size() > 4 ||
      std::any_of(columns.begin(), columns.end(), [](const auto& column) {
        return column.targetType != DataTypeId::kInt64 || column.isFinalizer ||
               (!column.wrapsSignedArithmetic &&
                column.funcType != AggregateFuncType::kCount);
      }))
    return std::nullopt;
  size_t totalRows = 0, domain = 0;
  label_t label = slices.front().front().anchorSrcLabel;
  for (const auto& slice : slices) {
    if (slice.back().anchorDst != kInvalidVid)
      return std::nullopt;
    totalRows += slice.size();
    domain = std::max(domain, size_t(slice.back().anchorSrc) + 1);
  }
  if (!domain || domain > (size_t{1} << 20) || totalRows < domain * 2)
    return std::nullopt;
  const size_t workers = std::min(slices.size(), (domain + 4095) / 4096);
  std::vector<std::vector<AggregatedTargetRow>> outputs(workers);
  std::vector<std::exception_ptr> errors(workers);
  std::atomic<bool> compatible{true};
  auto run = [&](size_t worker) {
    try {
      const size_t begin = domain * worker / workers;
      const size_t end = domain * (worker + 1) / workers;
      std::vector<int64_t> counts((end - begin) * columns.size(), 0);
      std::vector<uint8_t> present(end - begin, 0);
      for (const auto& slice : slices) {
        auto it = std::lower_bound(slice.begin(), slice.end(), begin,
            [](const auto& row, size_t key) { return row.anchorSrc < key; });
        for (; it != slice.end() && it->anchorSrc < end; ++it) {
          if (it->anchorSrcLabel != label || it->anchorDst != kInvalidVid ||
              it->columnContribs.size() != columns.size()) {
            compatible.store(false, std::memory_order_relaxed);
            return;
          }
          const auto key = it->anchorSrc - begin;
          present[key] |= 1;
          for (size_t column = 0; column < columns.size(); ++column) {
            const auto& contribution = it->columnContribs[column];
            if (contribution.type() == DataTypeId::kEmpty)
              continue;
            const bool wrapping = columns[column].wrapsSignedArithmetic;
            if (contribution.type() != DataTypeId::kInt64 ||
                (!wrapping && contribution.as_int64() < 0)) {
              compatible.store(false, std::memory_order_relaxed);
              return;
            }
            present[key] |= uint8_t{2} << column;
            auto& count = counts[key * columns.size() + column];
            if (wrapping)
              count = numeric::wrapAdd(count, contribution.as_int64());
            else if (__builtin_add_overflow(count, contribution.as_int64(),
                                            &count))
              THROW_RUNTIME_ERROR("Integer overflow in FILL aggregate maintenance");
          }
        }
      }
      std::vector<AggregatedTargetRow> output;
      output.reserve(end - begin);
      for (size_t key = 0; key < present.size(); ++key) {
        if (!present[key])
          continue;
        AggregatedTargetRow row;
        row.anchorSrc = begin + key;
        row.anchorSrcLabel = label;
        row.columnContribs.resize(columns.size());
        for (size_t column = 0; column < columns.size(); ++column)
          if (present[key] & (uint8_t{2} << column))
            row.columnContribs[column] =
                Property::from_int64(counts[key * columns.size() + column]);
        output.push_back(std::move(row));
      }
      outputs[worker] = std::move(output);
    } catch (...) {
      errors[worker] = std::current_exception();
    }
  };
  std::vector<std::thread> threads;
  threads.reserve(workers - 1);
  for (size_t worker = 1; worker < workers; ++worker)
    threads.emplace_back(run, worker);
  run(0);
  for (auto& thread : threads)
    thread.join();
  for (const auto& error : errors)
    if (error)
      std::rethrow_exception(error);
  if (!compatible.load(std::memory_order_relaxed))
    return std::nullopt;
  size_t count = 0;
  for (const auto& output : outputs)
    count += output.size();
  std::vector<AggregatedTargetRow> result;
  result.reserve(count);
  for (auto& output : outputs)
    result.insert(result.end(), std::make_move_iterator(output.begin()),
                  std::make_move_iterator(output.end()));
  return result;
}


// Pairwise parallel merge of sorted per-slice partial aggregates into one
// sorted vector carrying the per-target-key column sums. Every slice must be
// sorted by (anchorSrc, anchorDst) — ExecuteAggregatedSlice guarantees this.
// Equal keys sum their per-column contributions with TypedAdd, which is
// exactly what the writeback stage would otherwise accumulate serially.
std::vector<AggregatedTargetRow> MergeAggregatedRowsParallel(
    std::vector<std::vector<AggregatedTargetRow>> slices,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns) {
  slices.erase(std::remove_if(slices.begin(), slices.end(),
                              [](const auto& s) { return s.empty(); }),
               slices.end());
  if (slices.empty()) {
    return {};
  }
  auto mergePair = [&columns](std::vector<AggregatedTargetRow>& lhs,
                              std::vector<AggregatedTargetRow>& rhs) {
    std::vector<AggregatedTargetRow> out;
    out.reserve(lhs.size() + rhs.size());
    size_t i = 0;
    size_t j = 0;
    while (i < lhs.size() && j < rhs.size()) {
      const auto& l = lhs[i];
      const auto& r = rhs[j];
      const bool lFirst =
          l.anchorSrc < r.anchorSrc ||
          (l.anchorSrc == r.anchorSrc && l.anchorDst < r.anchorDst);
      if (lFirst) {
        out.push_back(std::move(lhs[i++]));
        continue;
      }
      if (l.anchorSrc == r.anchorSrc && l.anchorDst == r.anchorDst) {
        out.push_back(std::move(lhs[i++]));
        auto& merged = out.back();
        for (size_t ci = 0; ci < columns.size(); ++ci) {
          const auto& rc = r.columnContribs[ci];
          if (rc.type() == DataTypeId::kEmpty) {
            continue;
          }
          auto& mc = merged.columnContribs[ci];
          mc = mc.type() == DataTypeId::kEmpty
                   ? rc
                   : TypedAdd(mc, rc, /*sign=*/+1, columns[ci].targetType,
                              columns[ci].wrapsSignedArithmetic);
        }
        ++j;
        continue;
      }
      out.push_back(std::move(rhs[j++]));
    }
    while (i < lhs.size()) {
      out.push_back(std::move(lhs[i++]));
    }
    while (j < rhs.size()) {
      out.push_back(std::move(rhs[j++]));
    }
    return out;
  };

  // Tree reduction: each level merges adjacent pairs in parallel threads.
  const bool profile = FillMaintenanceProfileEnabled();
  const auto merge_start =
      profile ? std::chrono::steady_clock::now()
              : std::chrono::steady_clock::time_point{};
  if (auto compact = MergeCompactNodeInt64Rows(slices, columns)) {
    if (profile) {
      g_fill_maintenance_profile.merge_ns.fetch_add(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - merge_start).count(),
          std::memory_order_relaxed);
      LOG(INFO) << "FillMaintenanceProfile compact_node_merge columns="
                << columns.size() << " slices=" << slices.size()
                << " output_rows=" << compact->size();
    }
    return std::move(*compact);
  }
  while (slices.size() > 1) {
    const size_t pairs = slices.size() / 2;
    std::vector<std::vector<AggregatedTargetRow>> next(
        pairs + (slices.size() % 2));
    std::vector<std::thread> workers;
    workers.reserve(pairs);
    for (size_t p = 0; p < pairs; ++p) {
      workers.emplace_back([&, p]() {
        next[p] = mergePair(slices[2 * p], slices[2 * p + 1]);
      });
    }
    if (slices.size() % 2 == 1) {
      next.back() = std::move(slices.back());
    }
    for (auto& worker : workers) {
      worker.join();
    }
    slices = std::move(next);
  }
  if (profile) {
    g_fill_maintenance_profile.merge_ns.fetch_add(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - merge_start)
            .count(),
        std::memory_order_relaxed);
  }
  return std::move(slices.front());
}

std::optional<std::vector<AggregatedTargetRow>>
PatternMaterializedIndex::MatchAnchoredBatchAggregatedWithPipeline(
    PropertyGraph& graph, timestamp_t ts, size_t planIdx,
    const EdgeChangeBatch& changes,
    std::shared_ptr<const EdgeOwnershipMap> batchOwnership) {
  // Repeated-occurrence results are provisional until every occurrence has
  // succeeded. The caller records only results it actually writes back.
  if (const char* failure =
          neug::fill::env(neug::fill::TestHook::FailAggregateOccurrence)) {
    if (std::to_string(planIdx) == failure) return std::nullopt;
  }
  const bool staged = batchOwnership != nullptr;
  if (changes.empty()) {
    return std::vector<AggregatedTargetRow>{};
  }
  if (anchored_runtime_ == nullptr ||
      planIdx >= anchored_runtime_->occurrences.size() ||
      anchored_runtime_->occurrences[planIdx] == nullptr) {
    return std::nullopt;
  }

  auto& occurrence = *anchored_runtime_->occurrences[planIdx];
  auto recordGroupedRows = [&](size_t outputRows) {
    if (fill_type_ != static_cast<uint8_t>(FillEntryType::REL))
      return;
    const size_t rowsPerEvent = outputRows / changes.size() +
                                (outputRows % changes.size() != 0);
    occurrence.groupedRowsPerEvent.store(
        std::max<size_t>(1, rowsPerEvent), std::memory_order_relaxed);
  };
  const auto& eventTable = changes.front().identity;
  const auto& eventHop = path_edges_[traversal_plans_[planIdx].eventEdgeIdx];
  const bool tableMatches = std::any_of(
      eventHop.physical_label_pairs.begin(),
      eventHop.physical_label_pairs.end(), [&](const auto& labels) {
        return labels.first == eventTable.srcLabel &&
               labels.second == eventTable.dstLabel;
      });
  if (!tableMatches) {
    return std::vector<AggregatedTargetRow>{};
  }
  // A predicate-free directed three-hop COUNT can bind the changed first or
  // second edge and count only the two remaining adjacency witnesses.
  if (batchOwnership == nullptr && predicate_expr_ == nullptr &&
      pattern_ir_.nodesInfo.size() == 4 &&
      pattern_ir_.relsInfo.size() == 3 && path_edges_.size() == 3 &&
      aggregate_columns_.size() == 2 &&
      !row_count_column_.empty() && !distinct_count_node_pos_ &&
      !grouped_count_node_pos_ &&
      std::count_if(aggregate_columns_.begin(), aggregate_columns_.end(),
                    [&](const auto& col) {
                      return col.targetPropName == row_count_column_;
                    }) == 1 &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& col) {
                    return col.funcType == AggregateFuncType::kCount &&
                           col.targetType == DataTypeId::kInt64 &&
                           !col.isFinalizer && !col.wrapsSignedArithmetic;
                  })) {
    const auto& schema = graph.schema();
    std::array<size_t, 3> chain{3, 3, 3};
    std::array<size_t, 4> nodes{4, 4, 4, 4};
    auto physicalNodes = [&](size_t i) {
      const auto& rel = pattern_ir_.relsInfo[i];
      if (rel.relType != common::QueryRelType::NON_RECURSIVE)
        return std::pair<size_t, size_t>{4, 4};
      if (rel.edgeType == common::EdgeType::OUTGOING)
        return std::pair<size_t, size_t>{rel.srcNodeIdx, rel.dstNodeIdx};
      if (rel.edgeType == common::EdgeType::INCOMING)
        return std::pair<size_t, size_t>{rel.dstNodeIdx, rel.srcNodeIdx};
      return std::pair<size_t, size_t>{4, 4};
    };
    size_t proofs = 0;
    for (size_t first = 0; first < 3; ++first)
      for (size_t second = 0; second < 3; ++second)
        for (size_t third = 0; third < 3; ++third) {
          if (first == second || first == third || second == third) continue;
          const auto a = physicalNodes(first), b = physicalNodes(second),
                     c = physicalNodes(third);
          const std::array<size_t, 4> candidate{a.first, a.second, b.second, c.second};
          if (a.first != anchor_src_pos_ || a.second != b.first ||
              b.second != c.first || c.second != anchor_dst_pos_ ||
              std::set<size_t>(candidate.begin(), candidate.end()).size() != 4)
            continue;
          chain = {first, second, third};
          nodes = candidate;
          ++proofs;
        }
    bool exactTopology = proofs == 1 && node_all_labels_.size() == 4 &&
        anchor_label_pairs_.size() == 1;
    if (exactTopology)
      for (auto node : nodes)
        exactTopology &= node < 4 && node_all_labels_[node].size() == 1;
    const label_t forum = exactTopology ? node_all_labels_[nodes[0]].front() : 0;
    const label_t person = exactTopology ? node_all_labels_[nodes[1]].front() : 0;
    const label_t city = exactTopology ? node_all_labels_[nodes[2]].front() : 0;
    const label_t place = exactTopology ? node_all_labels_[nodes[3]].front() : 0;
    const label_t hasMember = exactTopology ? path_edges_[chain[0]].edge_label : 0;
    const label_t located = exactTopology ? path_edges_[chain[1]].edge_label : 0;
    const label_t partOf = exactTopology ? path_edges_[chain[2]].edge_label : 0;
    const bool exactEdges = exactTopology && hasMember != located &&
        hasMember != partOf && located != partOf &&
        path_edges_[chain[0]].physical_label_pairs.size() == 1 &&
        path_edges_[chain[1]].physical_label_pairs.size() == 1 &&
        path_edges_[chain[2]].physical_label_pairs.size() == 1 &&
        path_edges_[chain[0]].physical_label_pairs.front() ==
            std::pair<label_t, label_t>{forum, person} &&
        path_edges_[chain[1]].physical_label_pairs.front() ==
            std::pair<label_t, label_t>{person, city} &&
        path_edges_[chain[2]].physical_label_pairs.front() ==
            std::pair<label_t, label_t>{city, place};
    const bool memberEvent = eventTable.edgeLabel == hasMember &&
        eventTable.srcLabel == forum && eventTable.dstLabel == person;
    const bool locationEvent = eventTable.edgeLabel == located &&
        eventTable.srcLabel == person && eventTable.dstLabel == city;
    if ((memberEvent || locationEvent) && exactEdges && exactTopology &&
        anchor_label_pairs_.size() == 1 &&
        anchor_label_pairs_.front() == std::pair<label_t, label_t>{forum, place} &&
        schema.has_edge_label(forum, person, hasMember) &&
        schema.has_edge_label(person, city, located) &&
        schema.has_edge_label(city, place, partOf) &&
        std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                      [&](const auto& plan) {
                        return plan.edgeLabel == eventTable.edgeLabel;
                      }) == 1 &&
        std::all_of(changes.begin(), changes.end(), [&](const auto& change) {
          const auto& edge = change.identity;
          return edge.edgeLabel == eventTable.edgeLabel &&
                 edge.srcLabel == eventTable.srcLabel &&
                 edge.dstLabel == eventTable.dstLabel;
        })) {
      const bool profileDirect = FillMaintenanceProfileEnabled();
      const auto directStarted = profileDirect
          ? std::chrono::steady_clock::now()
          : std::chrono::steady_clock::time_point{};
      const size_t workers = std::min<size_t>(
          {std::max<size_t>(1, max_maintenance_workers_), size_t{16},
           std::max<size_t>(1, changes.size() /
                                  (locationEvent ? size_t{512} : size_t{8192}))});
      std::vector<phmap::flat_hash_map<uint64_t, int64_t>> partials(workers);
      std::vector<std::exception_ptr> errors(workers);
      auto countSlice = [&](size_t worker) {
        try {
          auto cityView = graph.GetGenericOutgoingGraphView(
              person, city, located, ts);
          auto memberView = graph.GetGenericIncomingGraphView(
              person, forum, hasMember, ts);
          auto countryView = graph.GetGenericOutgoingGraphView(
              city, place, partOf, ts);
          auto& partial = partials[worker];
          const size_t begin = changes.size() * worker / workers;
          const size_t end = changes.size() * (worker + 1) / workers;
          partial.reserve((end - begin) *
                          (locationEvent ? size_t{256} : size_t{1}));
          auto add = [&](vid_t forumVid, vid_t countryVid) {
            const uint64_t key =
                (uint64_t(forumVid) << 32) | uint64_t(countryVid);
            auto& count = partial[key];
            if (count == std::numeric_limits<int64_t>::max())
              THROW_RUNTIME_ERROR("Integer overflow in three-hop COUNT");
            ++count;
          };
          for (size_t i = begin; i < end; ++i) {
            const auto& event = changes[i].identity;
            if (memberEvent) {
              for (auto city : cityView.get_edges(event.dst))
                for (auto country : countryView.get_edges(city))
                  add(event.src, country);
            } else {
              for (auto forumVid : memberView.get_edges(event.src))
                for (auto country : countryView.get_edges(event.dst))
                  add(forumVid, country);
            }
          }
        } catch (...) { errors[worker] = std::current_exception(); }
      };
      std::vector<std::thread> threads;
      threads.reserve(workers - 1);
      for (size_t worker = 1; worker < workers; ++worker)
        threads.emplace_back(countSlice, worker);
      countSlice(0);
      for (auto& thread : threads)
        thread.join();
      for (const auto& error : errors)
        if (error)
          std::rethrow_exception(error);
      phmap::flat_hash_map<uint64_t, int64_t> combined;
      size_t estimate = 0;
      for (const auto& partial : partials)
        estimate += partial.size();
      combined.reserve(estimate);
      for (const auto& partial : partials)
        for (const auto& [key, amount] : partial) {
          auto& count = combined[key];
          if (__builtin_add_overflow(count, amount, &count))
            THROW_RUNTIME_ERROR("Integer overflow in three-hop COUNT merge");
        }
      std::vector<std::pair<uint64_t, int64_t>> ordered;
      ordered.reserve(combined.size());
      for (const auto& entry : combined)
        ordered.push_back(entry);
      std::sort(ordered.begin(), ordered.end(),
                [](const auto& lhs, const auto& rhs) {
                  return lhs.first < rhs.first;
                });
      std::vector<AggregatedTargetRow> rows;
      rows.reserve(ordered.size());
      for (const auto& [key, count] : ordered) {
        AggregatedTargetRow row;
        row.anchorSrc = static_cast<vid_t>(key >> 32);
        row.anchorDst = static_cast<vid_t>(key & 0xffffffff);
        row.anchorSrcLabel = forum;
        row.anchorDstLabel = place;
        row.columnContribs.assign(2, Property::from_int64(count));
        rows.push_back(std::move(row));
      }
      recordGroupedRows(rows.size());
      if (fill_registry_ && !staged)
        fill_registry_->RecordMaintenancePath(target_name_,
                                              "anchored_aggregate",
                                              changes.size(), rows.size());
      if (profileDirect)
        LOG(INFO) << "ThreeHopCountDirectProfile target=" << target_name_
                  << " events=" << changes.size()
                  << " rows=" << rows.size() << " elapsed_ns="
                  << std::chrono::duration_cast<std::chrono::nanoseconds>(
                         std::chrono::steady_clock::now() - directStarted)
                         .count();
      return rows;
    }
  }
  // A three-edge COUNT whose middle node has two physical labels can bind
  // the changed edge and traverse only the other two adjacency views.
  if (batchOwnership == nullptr &&
      predicate_expr_ == nullptr && pattern_ir_.nodesInfo.size() == 4 &&
      pattern_ir_.relsInfo.size() == 3 && path_edges_.size() == 3 &&
      aggregate_columns_.size() == 2 && !row_count_column_.empty() &&
      !distinct_count_node_pos_ && !grouped_count_node_pos_ &&
      std::count_if(aggregate_columns_.begin(), aggregate_columns_.end(),
                    [&](const auto& col) {
                      return col.targetPropName == row_count_column_;
                    }) == 1 &&
      std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& col) {
                    return col.funcType == AggregateFuncType::kCount &&
                           col.targetType == DataTypeId::kInt64 &&
                           !col.isFinalizer && !col.wrapsSignedArithmetic;
                  })) {
    const auto& schema = graph.schema();
    auto physicalNodes = [&](size_t i) {
      const auto& rel = pattern_ir_.relsInfo[i];
      if (rel.relType != common::QueryRelType::NON_RECURSIVE)
        return std::pair<size_t, size_t>{4, 4};
      if (rel.edgeType == common::EdgeType::OUTGOING)
        return std::pair<size_t, size_t>{rel.srcNodeIdx, rel.dstNodeIdx};
      if (rel.edgeType == common::EdgeType::INCOMING)
        return std::pair<size_t, size_t>{rel.dstNodeIdx, rel.srcNodeIdx};
      return std::pair<size_t, size_t>{4, 4};
    };
    std::array<size_t, 3> chain{3, 3, 3};
    std::array<size_t, 4> nodes{4, 4, 4, 4};
    size_t proofs = 0;
    for (size_t containerHop = 0; containerHop < 3; ++containerHop)
      for (size_t rootHop = 0; rootHop < 3; ++rootHop)
        for (size_t creatorHop = 0; creatorHop < 3; ++creatorHop) {
          if (containerHop == rootHop || containerHop == creatorHop ||
              rootHop == creatorHop) continue;
          const auto a = physicalNodes(containerHop), b = physicalNodes(rootHop),
                     c = physicalNodes(creatorHop);
          const std::array<size_t, 4> candidate{a.first, a.second, b.first, c.second};
          if (a.first != anchor_src_pos_ || a.second != b.second ||
              b.first != c.first || c.second != anchor_dst_pos_ ||
              std::set<size_t>(candidate.begin(), candidate.end()).size() != 4)
            continue;
          chain = {containerHop, rootHop, creatorHop};
          nodes = candidate;
          ++proofs;
        }
    bool exactTopology = proofs == 1 && node_all_labels_.size() == 4 &&
        anchor_label_pairs_.size() == 1;
    if (exactTopology)
      for (auto node : nodes) exactTopology &= node < 4;
    exactTopology = exactTopology && node_all_labels_[nodes[0]].size() == 1 &&
        node_all_labels_[nodes[1]].size() == 1 &&
        node_all_labels_[nodes[2]].size() == 2 &&
        node_all_labels_[nodes[3]].size() == 1;
    const label_t forum = exactTopology ? node_all_labels_[nodes[0]].front() : 0;
    const label_t post = exactTopology ? node_all_labels_[nodes[1]].front() : 0;
    const label_t person = exactTopology ? node_all_labels_[nodes[3]].front() : 0;
    label_t comment = 0;
    if (exactTopology) {
      const auto& messages = node_all_labels_[nodes[2]];
      exactTopology = std::count(messages.begin(), messages.end(), post) == 1;
      if (exactTopology)
        comment = messages[0] == post ? messages[1] : messages[0];
    }
    const label_t container = exactTopology ? path_edges_[chain[0]].edge_label : 0;
    const label_t root = exactTopology ? path_edges_[chain[1]].edge_label : 0;
    const label_t creator = exactTopology ? path_edges_[chain[2]].edge_label : 0;
    exactTopology = exactTopology && container != root && container != creator &&
        root != creator &&
        path_edges_[chain[0]].physical_label_pairs ==
            std::vector<std::pair<label_t, label_t>>{{forum, post}};
    if (exactTopology) {
      const std::set<std::pair<label_t, label_t>> rootPairs(
          path_edges_[chain[1]].physical_label_pairs.begin(),
          path_edges_[chain[1]].physical_label_pairs.end());
      const std::set<std::pair<label_t, label_t>> creatorPairs(
          path_edges_[chain[2]].physical_label_pairs.begin(),
          path_edges_[chain[2]].physical_label_pairs.end());
      exactTopology = path_edges_[chain[1]].physical_label_pairs.size() == 2 &&
          path_edges_[chain[2]].physical_label_pairs.size() == 2 &&
          rootPairs == std::set<std::pair<label_t, label_t>>{
          {comment, post}, {post, post}} &&
          creatorPairs == std::set<std::pair<label_t, label_t>>{
              {comment, person}, {post, person}};
    }
    const bool exactTables =
        schema.has_edge_label(forum, post, container) &&
        schema.has_edge_label(comment, post, root) &&
        schema.has_edge_label(post, post, root) &&
        schema.has_edge_label(comment, person, creator) &&
        schema.has_edge_label(post, person, creator);
    const bool eventTableAllowed =
        (eventTable.edgeLabel == container && eventTable.srcLabel == forum &&
         eventTable.dstLabel == post) ||
        (eventTable.edgeLabel == root &&
         (eventTable.srcLabel == comment || eventTable.srcLabel == post) &&
         eventTable.dstLabel == post) ||
        (eventTable.edgeLabel == creator &&
         (eventTable.srcLabel == comment || eventTable.srcLabel == post) &&
         eventTable.dstLabel == person);
    if (exactTopology && exactTables && eventTableAllowed &&
        anchor_label_pairs_.size() == 1 &&
        anchor_label_pairs_.front() ==
            std::pair<label_t, label_t>{forum, person} &&
        std::count_if(traversal_plans_.begin(), traversal_plans_.end(),
                      [&](const auto& plan) {
                        return plan.edgeLabel == eventTable.edgeLabel;
                      }) == 1 &&
        std::all_of(changes.begin(), changes.end(), [&](const auto& change) {
          const auto& edge = change.identity;
          if (edge.edgeLabel != eventTable.edgeLabel)
            return false;
          if (edge.edgeLabel == container)
            return edge.srcLabel == forum && edge.dstLabel == post;
          if (edge.edgeLabel == root)
            return (edge.srcLabel == comment || edge.srcLabel == post) &&
                   edge.dstLabel == post;
          return (edge.srcLabel == comment || edge.srcLabel == post) &&
                 edge.dstLabel == person;
        })) {
      const bool profileDirect = FillMaintenanceProfileEnabled();
      const auto directStarted = profileDirect
          ? std::chrono::steady_clock::now()
          : std::chrono::steady_clock::time_point{};
      const size_t workers = std::min<size_t>(
          {std::max<size_t>(1, max_maintenance_workers_), size_t{24},
           std::max<size_t>(1, changes.size() / 8192)});
      std::vector<phmap::flat_hash_map<uint64_t, int64_t>> partials(workers);
      std::vector<std::exception_ptr> errors(workers);
      auto countSlice = [&](size_t worker) {
        try {
          const auto containerIncoming = graph.GetGenericIncomingGraphView(
              post, forum, container, ts);
          const auto rootIncomingComment = graph.GetGenericIncomingGraphView(
              post, comment, root, ts);
          const auto rootIncomingPost = graph.GetGenericIncomingGraphView(
              post, post, root, ts);
          const auto rootOutgoingComment = graph.GetGenericOutgoingGraphView(
              comment, post, root, ts);
          const auto rootOutgoingPost = graph.GetGenericOutgoingGraphView(
              post, post, root, ts);
          const auto creatorOutgoingComment = graph.GetGenericOutgoingGraphView(
              comment, person, creator, ts);
          const auto creatorOutgoingPost = graph.GetGenericOutgoingGraphView(
              post, person, creator, ts);
          auto& partial = partials[worker];
          const size_t begin = changes.size() * worker / workers;
          const size_t end = changes.size() * (worker + 1) / workers;
          partial.reserve(end - begin);
          auto add = [&](vid_t forumVid, vid_t personVid) {
            const uint64_t key =
                (uint64_t(forumVid) << 32) | uint64_t(personVid);
            auto& count = partial[key];
            if (count == std::numeric_limits<int64_t>::max())
              THROW_RUNTIME_ERROR("Integer overflow in branched three-edge COUNT");
            ++count;
          };
          for (size_t i = begin; i < end; ++i) {
            const auto& event = changes[i].identity;
            if (event.edgeLabel == container) {
              for (auto message : rootIncomingComment.get_edges(event.dst))
                for (auto personVid :
                     creatorOutgoingComment.get_edges(message))
                  add(event.src, personVid);
              for (auto message : rootIncomingPost.get_edges(event.dst))
                for (auto personVid : creatorOutgoingPost.get_edges(message))
                  add(event.src, personVid);
            } else if (event.edgeLabel == root) {
              const auto authors = event.srcLabel == comment
                  ? creatorOutgoingComment.get_edges(event.src)
                  : creatorOutgoingPost.get_edges(event.src);
              for (auto forumVid : containerIncoming.get_edges(event.dst))
                for (auto personVid : authors)
                  add(forumVid, personVid);
            } else {
              const auto roots = event.srcLabel == comment
                  ? rootOutgoingComment.get_edges(event.src)
                  : rootOutgoingPost.get_edges(event.src);
              for (auto postVid : roots)
                for (auto forumVid : containerIncoming.get_edges(postVid))
                  add(forumVid, event.dst);
            }
          }
        } catch (...) { errors[worker] = std::current_exception(); }
      };
      std::vector<std::thread> threads;
      threads.reserve(workers - 1);
      for (size_t worker = 1; worker < workers; ++worker)
        threads.emplace_back(countSlice, worker);
      countSlice(0);
      for (auto& thread : threads)
        thread.join();
      for (const auto& error : errors)
        if (error)
          std::rethrow_exception(error);
      phmap::flat_hash_map<uint64_t, int64_t> combined;
      size_t estimate = 0;
      for (const auto& partial : partials)
        estimate += partial.size();
      combined.reserve(estimate);
      for (const auto& partial : partials)
        for (const auto& [key, amount] : partial) {
          auto& count = combined[key];
          if (__builtin_add_overflow(count, amount, &count))
            THROW_RUNTIME_ERROR("Integer overflow in branched three-edge COUNT merge");
        }
      std::vector<std::pair<uint64_t, int64_t>> ordered;
      ordered.reserve(combined.size());
      for (const auto& entry : combined)
        ordered.push_back(entry);
      std::sort(ordered.begin(), ordered.end(),
                [](const auto& lhs, const auto& rhs) {
                  return lhs.first < rhs.first;
                });
      std::vector<AggregatedTargetRow> rows;
      rows.reserve(ordered.size());
      for (const auto& [key, count] : ordered) {
        AggregatedTargetRow row;
        row.anchorSrc = static_cast<vid_t>(key >> 32);
        row.anchorDst = static_cast<vid_t>(key & 0xffffffff);
        row.anchorSrcLabel = forum;
        row.anchorDstLabel = person;
        row.columnContribs.assign(2, Property::from_int64(count));
        rows.push_back(std::move(row));
      }
      recordGroupedRows(rows.size());
      if (fill_registry_ && !staged)
        fill_registry_->RecordMaintenancePath(target_name_,
                                              "anchored_aggregate",
                                              changes.size(), rows.size());
      if (profileDirect)
        LOG(INFO) << "BranchedCountDirectProfile target=" << target_name_
                  << " edge=" << int(eventTable.edgeLabel)
                  << " events=" << changes.size() << " rows=" << rows.size()
                  << " elapsed_ns="
                  << std::chrono::duration_cast<std::chrono::nanoseconds>(
                         std::chrono::steady_clock::now() - directStarted)
                         .count();
      return rows;
    }
  }
  std::shared_ptr<const EdgeOwnershipMap> changedEdges;
  if (occurrence.requiresOwnership) {
    const bool hasPhysicalEvents = std::all_of(
        changes.begin(), changes.end(), [&](const EdgeChange& change) {
          const auto& edge = change.identity;
          return edge.valid() && edge.edgeLabel == eventTable.edgeLabel &&
                 edge.srcLabel == eventTable.srcLabel &&
                 edge.dstLabel == eventTable.dstLabel &&
                 change.kind == changes.front().kind;
        });
    if (!hasPhysicalEvents) {
      return std::nullopt;
    }
    changedEdges = std::move(batchOwnership);
    if (changedEdges == nullptr) {
      auto mutableChangedEdges = std::make_shared<EdgeOwnershipMap>();
      mutableChangedEdges->reserve(changes.size());
      for (const auto& change : changes) {
        auto [it, inserted] =
            mutableChangedEdges->emplace(change.identity, change.eventId);
        if (!inserted) {
          it->second = std::min(it->second, change.eventId);
        }
      }
      changedEdges = std::move(mutableChangedEdges);
    }
  }
  AnchoredRuntime::Variant* variant = nullptr;
  for (const auto& candidate : occurrence.variants) {
    if (changes.size() <= candidate->maxBatchRows) {
      variant = candidate.get();
      break;
    }
  }
  if (variant == nullptr ||
      (!variant->aggregated && !variant->degreeFastPath) ||
      variant->disabled.load(std::memory_order_relaxed)) {
    return std::nullopt;
  }
  if (occurrence.requiresOwnership && variant->ownershipState == nullptr) {
    return std::nullopt;
  }

  const auto& traversal = traversal_plans_[planIdx];

  // The degree-count shortcut needs no pipeline: count anchor endpoints in
  // parallel, sum per-key counts through the sorted merge and reuse the
  // ordinary flush. Correct because the shape implies one derivation per
  // event edge and a constant-1 COUNT contribution.
  if (variant->degreeFastPath) {
    const bool profile = FillMaintenanceProfileEnabled();
    const auto count_start =
        profile ? std::chrono::steady_clock::now()
                : std::chrono::steady_clock::time_point{};
    auto rows = MatchDegreeCountFastPath(changes.data(), changes.size(),
                                         pattern_ir_, traversal,
                                         aggregate_columns_,
                                         variant->anchorIsEventSrc,
                                         anchor_label_,
                                         graph.LidNum(anchor_label_),
                                         max_maintenance_workers_);
    if (profile) {
      g_fill_maintenance_profile.count_ns.fetch_add(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - count_start)
              .count(),
          std::memory_order_relaxed);
    }
    if (fill_registry_ && !staged)
      fill_registry_->RecordMaintenancePath(target_name_, "anchored_degree", changes.size(), rows.size());
    return rows;
  }

  const size_t availableWorkers = variant->workerPipelines.size() + 1;
  // Fused endpoint/degree counters do little work per event. Tiny slices
  // spend more time starting threads and merging identical keys than counting.
  const bool fusedCount =
      variant->inputContract && variant->inputContract->emits_aggregated_delta;
  const bool nodeTarget = fill_type_ == static_cast<uint8_t>(FillEntryType::NODE);
  const size_t targetVertices = nodeTarget ? graph.LidNum(anchor_label_) : 0;
  // Bound dense partials by both the target domain and the event batch.
  // A fixed 64K cutoff makes otherwise identical COUNT workloads allocate
  // generic rows for every worker as soon as the graph grows past it.
  // With at most eight workers, this permits at most 64 MiB of counters;
  // genuinely sparse or larger domains keep the ordinary sorted merge.
  const bool denseCountDomain =
      targetVertices != 0 && targetVertices <= (size_t{1} << 20) &&
      targetVertices <= std::max<size_t>(changes.size() * 2, size_t{1} << 16);
  const bool compactCount =
      nodeTarget && fusedCount && variant->keyColumnCount == 1 &&
      aggregate_columns_.size() == 1 && denseCountDomain &&
      aggregate_columns_[0].funcType == AggregateFuncType::kCount &&
      aggregate_columns_[0].targetType == DataTypeId::kInt64 &&
      !aggregate_columns_[0].isFinalizer;
  const size_t minEdgesPerWorker = fusedCount ? 8192 : kMinEdgesPerThread;
  const size_t denseWorkerLimit = targetVertices == 0 ? 1 :
      std::max<size_t>(1, (size_t{64} << 20) / (targetVertices * sizeof(int64_t)));
  const size_t countWorkerLimit = changes.size() >= (size_t{1} << 19) ? 24 : 8;
  const size_t workerLimit = nodeTarget && fusedCount &&
                                     variant->keyColumnCount == 1 &&
                                     (compactCount || targetVertices <= (1u << 16))
                                 ? std::min({availableWorkers, countWorkerLimit, denseWorkerLimit})
                                 : availableWorkers;
  const size_t groupedRowsPerEvent =
      occurrence.groupedRowsPerEvent.load(std::memory_order_relaxed);
  const bool highFanoutRel = !nodeTarget && variant->keyColumnCount == 2 &&
                             groupedRowsPerEvent >= 8;
  const size_t estimatedRows =
      highFanoutRel &&
              changes.size() > std::numeric_limits<size_t>::max() /
                                   groupedRowsPerEvent
          ? std::numeric_limits<size_t>::max()
          : changes.size() * (highFanoutRel ? groupedRowsPerEvent : 1);
  const size_t desiredWorkers =
      fusedCount
          ? std::max<size_t>(1, estimatedRows / minEdgesPerWorker)
          : std::max<size_t>(1, estimatedRows / kMinEdgesPerThread +
                                   (estimatedRows % kMinEdgesPerThread != 0));
  const size_t parallelWorkers = std::min(
      {workerLimit, desiredWorkers,
       std::max<size_t>(1, changes.size() / size_t{16})});

  // Serial path, also used for small batches where thread spawn does not
  // amortize. The primary pipeline instance is guarded by the variant mutex.
  if (parallelWorkers <= 1 ||
      (!highFanoutRel && changes.size() < kParallelThreshold)) {
    std::lock_guard<std::mutex> lock(variant->executeMutex);
    if (variant->disabled.load(std::memory_order_relaxed)) {
      return std::nullopt;
    }
    if (variant->ownershipState != nullptr) {
      variant->ownershipState->changedEdges = changedEdges;
    }
    execution::ScopedIncomingEdgeIdentityElision elideIdentity(
        variant->edgeIdentityUnobserved);
    auto rows = ExecuteAggregatedSlice(
        graph, ts, changes.data(), changes.size(), target_name_, pattern_ir_,
        traversal, aggregate_columns_, variant->eventSrcAlias,
        variant->eventDstAlias, variant->eventRelAlias,
        variant->keyColumnCount, variant->keyAliases,
        variant->partialAliases, variant->inputContract, variant->disabled,
        variant->pipeline);
    if (variant->ownershipState != nullptr) {
      variant->ownershipState->changedEdges.reset();
    }
    if (rows) {
      recordGroupedRows(rows->size());
      if (fill_registry_ && !staged)
        fill_registry_->RecordMaintenancePath(target_name_, "anchored_aggregate", changes.size(), rows->size());
    }
    return rows;
  }

  // Parallel path: split the batch across dedicated pipeline instances. For
  // repeated labels every slice sees the complete logical batch's immutable
  // ownership map, filters locally, and only then performs its partial
  // GroupBy. A derivation therefore survives in exactly one occurrence and
  // slice; worker partials merge by plain per-key accumulation.
  //
  // The variant mutex still covers the whole dispatch: concurrent batches
  // (for example cascaded notifications from another connection) must not
  // share worker instances, and this also matches the serial-path semantics.
  std::lock_guard<std::mutex> lock(variant->executeMutex);
  if (variant->disabled.load(std::memory_order_relaxed)) {
    return std::nullopt;
  }
  if (variant->ownershipState != nullptr) {
    if (variant->workerOwnershipStates.size() + 1 < parallelWorkers) {
      return std::nullopt;
    }
    variant->ownershipState->changedEdges = changedEdges;
    for (size_t w = 1; w < parallelWorkers; ++w) {
      if (variant->workerOwnershipStates[w - 1] == nullptr) {
        return std::nullopt;
      }
      variant->workerOwnershipStates[w - 1]->changedEdges = changedEdges;
    }
  }
  std::vector<std::optional<std::vector<AggregatedTargetRow>>> slices(
      parallelWorkers);
  // Fused COUNT pipelines emit one integer per target. Keep worker partials
  // as integers for small node domains, avoiding repeated conversion to
  // generic aggregate rows for authors shared by several worker outputs.
  std::vector<std::vector<int64_t>> denseCounts;
  if (compactCount)
    denseCounts.assign(parallelWorkers,
                       std::vector<int64_t>(targetVertices, 0));
  const bool profileSlices = compactCount && FillMaintenanceProfileEnabled();
  const auto dispatchStarted = profileSlices
                                   ? std::chrono::steady_clock::now()
                                   : std::chrono::steady_clock::time_point{};
  std::vector<std::exception_ptr> errors(parallelWorkers);
  auto executeSlice = [&](size_t worker) {
    try {
      const size_t begin = changes.size() * worker / parallelWorkers;
      const size_t end = changes.size() * (worker + 1) / parallelWorkers;
      auto& pipeline = worker == 0 ? variant->pipeline
                                   : variant->workerPipelines[worker - 1];
      execution::ScopedIncomingEdgeIdentityElision elideIdentity(
          variant->edgeIdentityUnobserved);
      slices[worker] = ExecuteAggregatedSlice(
          graph, ts, changes.data() + begin, end - begin, target_name_,
          pattern_ir_, traversal, aggregate_columns_, variant->eventSrcAlias,
          variant->eventDstAlias, variant->eventRelAlias,
          variant->keyColumnCount, variant->keyAliases, variant->partialAliases,
          variant->inputContract, variant->disabled, pipeline,
          compactCount ? &denseCounts[worker] : nullptr);
    } catch (...) { errors[worker] = std::current_exception(); }
  };
  std::vector<std::thread> workers;
  workers.reserve(parallelWorkers - 1);
  for (size_t worker = 1; worker < parallelWorkers; ++worker)
    workers.emplace_back(executeSlice, worker);
  executeSlice(0);
  for (auto& worker : workers)
    worker.join();
  if (variant->ownershipState != nullptr) {
    variant->ownershipState->changedEdges.reset();
    for (size_t w = 1; w < parallelWorkers; ++w) {
      variant->workerOwnershipStates[w - 1]->changedEdges.reset();
    }
  }
  for (size_t w = 0; w < parallelWorkers; ++w) {
    if (errors[w] != nullptr || !slices[w].has_value()) {
      // One slice failed: fall back. The caller then retries through the
      // legacy matcher (the variant may have been disabled by the failure).
      return std::nullopt;
    }
  }
  if (compactCount) {
    const bool profile = FillMaintenanceProfileEnabled();
    const auto mergeStarted = profile ? std::chrono::steady_clock::now()
                                      : std::chrono::steady_clock::time_point{};
    std::vector<AggregatedTargetRow> merged;
    merged.reserve(targetVertices);
    for (size_t vertex = 0; vertex < targetVertices; ++vertex) {
      int64_t count = 0;
      for (const auto& partial : denseCounts)
        if (__builtin_add_overflow(count, partial[vertex], &count))
          THROW_RUNTIME_ERROR("Integer overflow in FILL aggregate maintenance");
      if (!count)
        continue;
      AggregatedTargetRow row;
      row.anchorSrc = static_cast<vid_t>(vertex);
      row.anchorSrcLabel = anchor_label_;
      row.columnContribs.push_back(Property::from_int64(count));
      merged.push_back(std::move(row));
    }
    if (profile) {
      const auto mergeNs = std::chrono::duration_cast<std::chrono::nanoseconds>(
                               std::chrono::steady_clock::now() - mergeStarted)
                               .count();
      g_fill_maintenance_profile.merge_ns.fetch_add(mergeNs,
                                                    std::memory_order_relaxed);
      LOG(INFO) << "FillMaintenanceProfile dense_count_merge workers="
                << parallelWorkers << " vertices=" << targetVertices
                << " merge_ns=" << mergeNs << " dispatch_ns="
                << std::chrono::duration_cast<std::chrono::nanoseconds>(
                       mergeStarted - dispatchStarted)
                       .count();
    }
    if (fill_registry_ && !staged)
      fill_registry_->RecordMaintenancePath(target_name_, "anchored_aggregate",
                                            changes.size(), merged.size());
    return merged;
  }
  // Slices are sorted by target key; a parallel tree merge sums the
  // per-key partials so no serial hash-map accumulation remains on the
  // maintenance critical path.
  std::vector<std::vector<AggregatedTargetRow>> sortedSlices;
  sortedSlices.reserve(parallelWorkers);
  for (auto& slice : slices) {
    sortedSlices.push_back(std::move(*slice));
  }
  auto merged = MergeAggregatedRowsParallel(std::move(sortedSlices),
                                     aggregate_columns_);
  recordGroupedRows(merged.size());
  if (fill_registry_ && !staged)
    fill_registry_->RecordMaintenancePath(target_name_, "anchored_aggregate", changes.size(), merged.size());
  return merged;
}

}  // namespace neug
