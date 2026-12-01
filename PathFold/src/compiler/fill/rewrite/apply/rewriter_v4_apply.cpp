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
#include "neug/compiler/binder/rewriter/rewriter_v4.h"
#include <algorithm>
#include <bitset>
#include <cctype>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <functional>
#include <initializer_list>
#include <iostream>
#include <map>
#include <memory>
#include <optional>
#include <queue>
#include <set>
#include <stdexcept>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>
#include "glog/logging.h"
#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/bound_scan_source.h"
#include "neug/compiler/binder/expression/aggregate_function_expression.h"
#include "neug/compiler/binder/expression/case_expression.h"
#include "neug/compiler/binder/expression/expression.h"
#include "neug/compiler/binder/expression/expression_util.h"
#include "neug/compiler/binder/expression/index_predicate_key.h"
#include "neug/compiler/binder/expression/index_rewrite_template_matcher.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/node_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/expression/scalar_function_expression.h"
#include "neug/compiler/binder/expression/variable_expression.h"
#include "neug/compiler/binder/expression_visitor.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/normalized_query_part.h"
#include "neug/compiler/binder/query/query_graph.h"
#include "neug/compiler/binder/query/query_graph_label_analyzer.h"
#include "neug/compiler/binder/query/reading_clause/bound_join_hint.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/binder/query/reading_clause/bound_unwind_clause.h"
#include "neug/compiler/binder/query/updating_clause/bound_set_clause.h"
#include "neug/compiler/binder/rewriter/aggregate_endpoint_set_rewriter.h"
#include "neug/compiler/binder/rewriter/bound_rewrite_trace.h"
#include "neug/compiler/binder/rewriter/complete_key_group_rewriter.h"
#include "neug/compiler/binder/rewriter/distinct_fill_shape.h"
#include "neug/compiler/binder/rewriter/endpoint_projection_contract.h"
#include "neug/compiler/binder/rewriter/fill_predicate_signature.h"
#include "neug/compiler/binder/rewriter/rewrite_events.h"
#include "neug/compiler/binder/rewriter/same_attribute_edge_rewriter.h"
#include "neug/compiler/binder/rewriter/weighted_pattern_index_rewriter.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/function_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/node_table_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/common/assert.h"
#include "neug/compiler/common/constants.h"
#include "neug/compiler/common/copier_config/file_scan_info.h"
#include "neug/compiler/common/enums/expression_type.h"
#include "neug/compiler/common/pattern_ir.h"
#include "neug/compiler/common/types/value/value.h"
#include "neug/compiler/common/vector/value_vector.h"
#include "neug/compiler/function/built_in_function_utils.h"
#include "neug/compiler/function/schema/vector_node_rel_functions.h"
#include "neug/compiler/function/struct/vector_struct_functions.h"
#include "neug/compiler/index/bound_index_candidate_adapter.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_registry.h"
#include "neug/compiler/parser/expression/parsed_case_expression.h"
#include "neug/compiler/parser/expression/parsed_function_expression.h"
#include "neug/compiler/parser/expression/parsed_literal_expression.h"
#include "neug/compiler/parser/expression/parsed_property_expression.h"
#include "neug/compiler/parser/expression/parsed_variable_expression.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/query/graph_pattern/pattern_element.h"
#include "neug/compiler/parser/query/reading_clause/match_clause.h"
#include "neug/compiler/parser/query/regular_query.h"
#include "neug/compiler/storage/stats_manager.h"
#include "neug/compiler/storage/store/node_table.h"
#include "neug/fill/config.h"
#include "neug/fill/definition.h"
#include "neug/utils/exception/exception.h"
#include "../rewriter_v4_internal.h"

using namespace neug::common;
using namespace neug::catalog;
namespace neug {
namespace binder {
using namespace rewriter_v4_detail;

namespace {

// Entry-presence value for an existing REL host (paper Sec. 4, psi): the
// hidden COUNT(*) row-count state of this FILL when the read is one
// single-table, single-direction column; otherwise the stored COUNT read for
// a COUNT aggregate. Returns nullptr when neither exists.
static std::shared_ptr<Expression> makeRelEntryPresence(
    const FillIndexAuxInfo& indexInfo, catalog::TableCatalogEntry* table,
    table_id_t tableID, const std::string& relUniqueName,
    const std::string& relRawName, bool composedRead,
    const std::string& aggregateFunctionName,
    const std::shared_ptr<Expression>& storedValue) {
  const auto rowCountColumn =
      fill::FillIndexDefinition(indexInfo).sourceRowCountColumn(table);
  if (!composedRead && !rowCountColumn.empty()) {
    return makeFillPropertyExpressionImpl(table, tableID, relUniqueName,
                                          relRawName, rowCountColumn);
  }
  if ((aggregateFunctionName == "COUNT" ||
       aggregateFunctionName == "COUNT_STAR") &&
      storedValue != nullptr)
    return deepCopyShared(storedValue);
  return nullptr;
}

static std::unordered_set<std::string> collectPropertyVarUniqueNames(
    const std::shared_ptr<Expression>& expr) {
  std::unordered_set<std::string> vars;
  if (expr == nullptr) {
    return vars;
  }
  PropertyExprCollector collector;
  collector.visit(expr);
  for (auto& p : collector.getPropertyExprs()) {
    if (p == nullptr || p->expressionType != ExpressionType::PROPERTY) {
      continue;
    }
    auto* prop = p->ptrCast<PropertyExpression>();
    if (prop == nullptr) {
      continue;
    }
    vars.insert(prop->getVariableName());
  }
  return vars;
}

static bool expressionHasDistinctAggregateOnVar(
    const std::shared_ptr<Expression>& expr, const std::string& varUniqueName) {
  if (expr == nullptr) {
    return false;
  }
  if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    auto* aggregate = expr->ptrCast<AggregateFunctionExpression>();
    if (aggregate != nullptr && aggregate->isDistinct()) {
      for (auto i = 0u; i < expr->getNumChildren(); ++i) {
        if (collectDependentVarNames(expr->getChild(i)).contains(varUniqueName)) {
          return true;
        }
      }
    }
  }
  for (auto i = 0u; i < expr->getNumChildren(); ++i) {
    if (expressionHasDistinctAggregateOnVar(expr->getChild(i), varUniqueName)) {
      return true;
    }
  }
  return false;
}

static bool queryPartHasDistinctAggregateOnVar(
    const NormalizedQueryPart& queryPart, const std::string& varUniqueName) {
  if (!queryPart.hasProjectionBody()) {
    return false;
  }
  const auto* projection = queryPart.getProjectionBody();
  for (auto& expr : projection->getAggregateExpressions()) {
    if (expressionHasDistinctAggregateOnVar(expr, varUniqueName)) {
      return true;
    }
  }
  for (auto& expr : projection->getProjectionExpressions()) {
    if (expressionHasDistinctAggregateOnVar(expr, varUniqueName)) {
      return true;
    }
  }
  return false;
}

static std::unordered_set<std::string> collectProjectionDependencies(
    const NormalizedQueryPart& queryPart) {
  std::unordered_set<std::string> deps;
  if (!queryPart.hasProjectionBody()) {
    return deps;
  }
  const auto* projection = queryPart.getProjectionBody();
  auto addDeps = [&deps](const expression_vector& exprs) {
    for (auto& expr : exprs) {
      for (auto& dep : collectDependentVarNames(expr)) {
        deps.insert(dep);
      }
    }
  };
  addDeps(projection->getProjectionExpressions());
  addDeps(projection->getGroupByExpressions());
  addDeps(projection->getAggregateExpressions());
  addDeps(projection->getOrderByExpressions());
  if (queryPart.hasProjectionBodyPredicate()) {
    for (auto& dep : collectDependentVarNames(queryPart.getProjectionBodyPredicate())) {
      deps.insert(dep);
    }
  }
  return deps;
}

static std::optional<std::pair<std::shared_ptr<NodeExpression>,
                               std::shared_ptr<NodeExpression>>>
getDirectedFillRelEndpoints(
    const std::vector<std::shared_ptr<NodeExpression>>& endpointNodes,
    const catalog::FillIndexAuxInfo& indexInfo) {
  if (endpointNodes.size() != 2 || indexInfo.isFillUndirectedRel()) {
    return std::nullopt;
  }
  if (!indexInfo.getSrcNodeUniqueName().empty() &&
      !indexInfo.getDstNodeUniqueName().empty()) {
    return std::make_pair(endpointNodes[0], endpointNodes[1]);
  }
  if (indexInfo.getSrcTableId() == indexInfo.getDstTableId()) {
    return std::nullopt;
  }
  auto firstIsSrc = nodeHasTableID(endpointNodes[0], indexInfo.getSrcTableId());
  auto firstIsDst = nodeHasTableID(endpointNodes[0], indexInfo.getDstTableId());
  auto secondIsSrc =
      nodeHasTableID(endpointNodes[1], indexInfo.getSrcTableId());
  auto secondIsDst =
      nodeHasTableID(endpointNodes[1], indexInfo.getDstTableId());
  if (firstIsSrc && secondIsDst) {
    return std::make_pair(endpointNodes[0], endpointNodes[1]);
  }
  if (secondIsSrc && firstIsDst) {
    return std::make_pair(endpointNodes[1], endpointNodes[0]);
  }
  return std::nullopt;
}

static std::shared_ptr<RelExpression> findExistingFillRelExpression(
    const std::vector<std::shared_ptr<RelExpression>>& relExpressions,
    const catalog::FillIndexAuxInfo& indexInfo,
    const std::vector<std::shared_ptr<NodeExpression>>& endpointNodes,
    const RelLabelMap& relLabels) {
  if (endpointNodes.size() != 2) {
    return nullptr;
  }
  const auto sameNode = [](const std::shared_ptr<NodeExpression>& lhs,
                           const std::shared_ptr<NodeExpression>& rhs) {
    return lhs == rhs ||
           (lhs != nullptr && rhs != nullptr &&
            lhs->getUniqueName() == rhs->getUniqueName());
  };
  auto directedEndpoints = getDirectedFillRelEndpoints(endpointNodes, indexInfo);
  for (auto& rel : relExpressions) {
    if (rel == nullptr || rel->getSingleEntry() == nullptr ||
        tableLabel(rel->getSingleEntry(), relLabels) !=
            indexInfo.getTableName()) {
      continue;
    }
    if (directedEndpoints.has_value()) {
      if (sameNode(rel->getSrcNode(), directedEndpoints->first) &&
          sameNode(rel->getDstNode(), directedEndpoints->second)) {
        return rel;
      }
      if (indexInfo.getSrcTableId() == indexInfo.getDstTableId() &&
          rel->getDirectionType() == RelDirectionType::BOTH &&
          sameNode(rel->getSrcNode(), directedEndpoints->second) &&
          sameNode(rel->getDstNode(), directedEndpoints->first)) {
        return rel;
      }
      continue;
    }
    if ((sameNode(rel->getSrcNode(), endpointNodes[0]) &&
         sameNode(rel->getDstNode(), endpointNodes[1])) ||
        (sameNode(rel->getSrcNode(), endpointNodes[1]) &&
         sameNode(rel->getDstNode(), endpointNodes[0]))) {
      return rel;
    }
  }
  return nullptr;
}

static std::shared_ptr<RelExpression> synthesizeFillRelExpression(
    Binder* binder, main::ClientContext* clientContext,
    const catalog::FillIndexAuxInfo& indexInfo,
    const std::vector<std::shared_ptr<NodeExpression>>& endpointNodes,
    bool endpointsOnly = false) {
  if (binder == nullptr) {
    THROW_INDEX_EXCEPTION(
        "Rewriter requires a Binder to synthesize relationship indexes.");
  }
  if (endpointNodes.size() != 2) {
    return nullptr;
  }

  auto relEntries = binder->bindRelTableEntries({indexInfo.getTableName()});
  if (relEntries.empty()) {
    THROW_INDEX_EXCEPTION("Cannot find fill relationship table: " +
                          indexInfo.getTableName());
  }

  auto directionType = indexInfo.isFillUndirectedRel() ? RelDirectionType::BOTH
                                                       : RelDirectionType::SINGLE;
  auto srcNode = endpointNodes[0];
  auto dstNode = endpointNodes[1];
  if (auto directedEndpoints =
          getDirectedFillRelEndpoints(endpointNodes, indexInfo);
      directedEndpoints.has_value()) {
    srcNode = directedEndpoints->first;
    dstNode = directedEndpoints->second;
  } else if (!indexInfo.isFillUndirectedRel()) {
    LOG(INFO) << "Falling back to BOTH direction while synthesizing "
              << indexInfo.getTableName()
              << " because fill endpoints could not be oriented.";
    directionType = RelDirectionType::BOTH;
  }

  // An endpoint-only projection still gets a fresh binder identity for each
  // occurrence. Leaving its variable anonymous lets the planner expand directly
  // to its neighbor without materializing an unused relationship column.
  return binder->createNonRecursiveQueryRel(
      endpointsOnly ? "" : indexInfo.getTableName(), relEntries, srcNode,
      dstNode, directionType);
}

}  // namespace

void RewriterV4::nodeIndexRewrite(NormalizedQueryPart& queryPart,
                                   BoundMatchClause& matchClause,
                                   PatternIR& nodesIR,
                                   catalog::IndexCatalogEntry& indexEntry,
                                   QueryGraph& matchedGraph) {
  auto& indexInfo = indexEntry.getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto& indexIR = indexInfo.getPatternIR();
  auto& indexNodesInfo = indexIR.nodesInfo;
  auto* patternGraph = &matchedGraph;
  // Find anchor node by table uniqName.
  auto anchorIdx = findAnchorInIndexIR(indexInfo);
  NEUG_ASSERT(anchorIdx < indexNodesInfo.size() && indexNodesInfo[anchorIdx].matchedIdx != UINT64_MAX);
  auto targetNode = patternGraph->getQueryNode(indexNodesInfo[anchorIdx].matchedIdx);

  std::unordered_set<std::string> matchedRelNames;
  for (const auto& rel : indexIR.relsInfo) {
    if (rel.matchedIdx != UINT64_MAX && rel.matchedIdx < nodesIR.relsInfo.size())
      matchedRelNames.insert(nodesIR.relsInfo[rel.matchedIdx].uniqName);
  }

  std::unordered_set<std::string> retainedBoundaryNodes;
  if (binder != nullptr) {
    auto fillTable = getFillTableContext(indexInfo);
    if (fillTable.has_value()) {
      for (auto& rel : patternGraph->getQueryRels()) {
        if (matchedRelNames.contains(rel->getUniqueName())) continue;
        for (const auto& sharedNode : {rel->getSrcNode(), rel->getDstNode()}) {
          const auto found = nodesIR.nodeUniqNameToPos.find(sharedNode->getUniqueName());
          if (found == nodesIR.nodeUniqNameToPos.end()) continue;
          const auto boundaryIndexPos = nodesIR.nodesInfo[found->second].matchedIdx;
          if (boundaryIndexPos == UINT64_MAX || boundaryIndexPos == anchorIdx) continue;
          auto mapping = findNodeBoundaryProperty(boundaryIndexPos, indexInfo, clientContext);
          if (!mapping.has_value()) continue;
          if (!retainedBoundaryNodes.insert(sharedNode->getUniqueName()).second) continue;
          auto filledProperty = makeFillPropertyExpression(
              *fillTable,
              PropertyRewriteTarget{targetNode->getUniqueName(),
                                    targetNode->getVariableName(),
                                    mapping->second});
          auto sharedProperty = sharedNode->getPropertyExpression(mapping->first);
          auto equality = binder->getExpressionBinder()->bindComparisonExpression(
              ExpressionType::EQUALS,
              expression_vector{std::move(filledProperty), std::move(sharedProperty)});
          matchClause.setPredicate(
              binder->getExpressionBinder()->combineBooleanExpressions(
                  ExpressionType::AND, matchClause.getPredicate(), std::move(equality)));
        }
      }
    }
  }

  QueryGraph graph;
  for (auto& rel : patternGraph->getQueryRels()) {
    if (!matchedRelNames.contains(rel->getUniqueName())) addRelAndEndpoints(graph, rel);
  }
  std::shared_ptr<NodeExpression> boundAnchorNode;
  for (uint32_t clauseIdx = 0;
       clauseIdx < queryPart.getNumReadingClause() && boundAnchorNode == nullptr;
       ++clauseIdx) {
    auto* clause = queryPart.getReadingClause(clauseIdx);
    if (clause == &matchClause) {
      break;
    }
    if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
      continue;
    }
    auto* collection =
        clause->cast<BoundMatchClause>().getQueryGraphCollectionUnsafe();
    for (uint32_t graphIdx = 0;
         graphIdx < collection->getNumQueryGraphs(); ++graphIdx) {
      for (const auto& node :
           collection->getQueryGraph(graphIdx)->getQueryNodes()) {
        if (node != nullptr &&
            node->getUniqueName() == targetNode->getUniqueName()) {
          boundAnchorNode = node;
          break;
        }
      }
    }
  }
  bool anchorAlreadyBound = boundAnchorNode != nullptr;
  bool anchorBoundByEarlierPart = false;
  if (currentQuery_ != nullptr) {
    for (uint32_t partIdx = 0; partIdx < currentQuery_->getNumQueryParts();
         ++partIdx) {
      if (anchorAlreadyBound) {
        break;
      }
      auto* part = currentQuery_->getQueryPartUnsafe(partIdx);
      if (part == &queryPart) {
        break;
      }
      if (!part->hasProjectionBody()) {
        continue;
      }
      for (const auto& projection :
           part->getProjectionBody()->getProjectionExpressions()) {
        if (projection != nullptr && ExpressionUtil::isNodePattern(*projection) &&
            projection->getUniqueName() == targetNode->getUniqueName()) {
          boundAnchorNode =
              std::static_pointer_cast<NodeExpression>(projection);
          anchorAlreadyBound = true;
          anchorBoundByEarlierPart = true;
          break;
        }
      }
      if (anchorAlreadyBound) {
        break;
      }
    }
  }
  if (boundAnchorNode != nullptr) {
    for (auto& [_, target] : propertyRewriteTargets) {
      if (target.newVarUniqueName == targetNode->getUniqueName()) {
        target.newVarUniqueName = boundAnchorNode->getUniqueName();
        target.newVarRawName = boundAnchorNode->getVariableName();
        target.targetNode = boundAnchorNode;
      }
    }
  }
  // Aggregate expressions are rewritten to properties on the FILL anchor. If
  // every matched relationship is eliminated, the anchor must still be scanned
  // so those properties and any key predicate remain bound in the plan. An
  // anchor carried by an earlier QueryPart is already in scope and must not be
  // scanned again, otherwise execution attempts to set the same column twice.
  // The binding can come from either an earlier QueryPart or an earlier MATCH
  // in this QueryPart. WITH aliases preserve the bound unique identity; a
  // reused spelling after WITH dropped the old node denotes a fresh binding.
  // Raw variable names therefore cannot establish that an anchor is in scope.
  // A set-only presence read also needs a MATCH boundary for its Boolean
  // predicate. Keeping the same bound node here is an identity join, not a
  // fresh binding. Otherwise removing an empty MATCH would discard the test
  // and admit input anchors whose source has no qualifying witness.
  // [merge] develop keeps an empty MATCH when a presence/row-count filter
  // remains; selection 4ca73acf-era BI11 fix keeps one when an anchor carried
  // by WITH still has value/presence filters. Keep both conditions.
  const bool keepsMandatoryFilter =
      matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
      (matchClause.hasPredicate() || !indexInfo.getPresenceColumns().empty() ||
       (hasOnlyPublicNodeProjections(indexInfo) && !indexInfo.getRowCountColumn().empty()));
  const bool anchorCarriesBoundFilter =
      anchorBoundByEarlierPart &&
      matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
      (matchClause.hasPredicate() || !indexInfo.getPresenceColumns().empty());
  if (!anchorAlreadyBound || aggregateEndpointPresenceOnlyCandidate ||
      keepsMandatoryFilter || anchorCarriesBoundFilter) {
    graph.addQueryNode(targetNode);
    if (matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH &&
        !indexInfo.getRowCountColumn().empty()) {
      auto present = binder->getExpressionBinder()->bindComparisonExpression(
          ExpressionType::GREATER_THAN,
          expression_vector{makeFillPropertyExpression(*getFillTableContext(indexInfo),
              PropertyRewriteTarget{targetNode->getUniqueName(), targetNode->getVariableName(), indexInfo.getRowCountColumn()}),
              binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}))});
      matchClause.setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(
          ExpressionType::AND, matchClause.getPredicate(), present));
    }
  }

  for (auto& pr : patternGraph->queryNodeNameToPosMap) {
    visitedNodeUniqNames.insert(pr.first);
  }
  for (auto& pr : patternGraph->queryRelNameToPosMap) {
    visitedNodeUniqNames.insert(pr.first);
  }
  *patternGraph = std::move(graph);
}

void RewriterV4::stageSelectiveVariadicAnchorSplit(
    NormalizedQueryPart& queryPart, BoundMatchClause& matchClause,
    QueryGraph& queryGraph, const std::shared_ptr<RelExpression>& bridgeRel) {
  if (pendingPreQueryPart.has_value() || bridgeRel == nullptr ||
      queryPart.getNumReadingClause() != 1 || queryPart.hasProjectionBodyPredicate() ||
      matchClause.getMatchClauseType() != MatchClauseType::MATCH) {
    return;
  }

  auto srcNode = bridgeRel->getSrcNode();
  auto dstNode = bridgeRel->getDstNode();
  if (srcNode == nullptr || dstNode == nullptr) {
    return;
  }

  auto srcHasDistinctAggregate =
      queryPartHasDistinctAggregateOnVar(queryPart, srcNode->getUniqueName());
  auto dstHasDistinctAggregate =
      queryPartHasDistinctAggregateOnVar(queryPart, dstNode->getUniqueName());
  if (srcHasDistinctAggregate == dstHasDistinctAggregate) {
    return;
  }

  // Removing duplicate prefix paths is only safe when every aggregate is
  // duplicate-insensitive. Conservatively accept DISTINCT aggregates only.
  for (auto& expr : queryPart.getProjectionBody()->getAggregateExpressions()) {
    if (expr->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
        !expr->constCast<AggregateFunctionExpression>().isDistinct()) {
      return;
    }
  }

  auto anchorNode = srcHasDistinctAggregate ? srcNode : dstNode;
  auto restEndpoint = srcHasDistinctAggregate ? dstNode : srcNode;
  if (!queryGraph.containsQueryNode(anchorNode->getUniqueName()) ||
      !queryGraph.containsQueryNode(restEndpoint->getUniqueName())) {
    return;
  }

  std::unordered_map<std::string, std::vector<std::shared_ptr<RelExpression>>> adj;
  for (auto& rel : queryGraph.getQueryRels()) {
    if (rel == nullptr || rel->getUniqueName() == bridgeRel->getUniqueName()) {
      continue;
    }
    adj[rel->getSrcNodeName()].push_back(rel);
    adj[rel->getDstNodeName()].push_back(rel);
  }

  auto collectComponent = [&adj](const std::string& start) {
    std::unordered_set<std::string> nodes;
    std::queue<std::string> queue;
    nodes.insert(start);
    queue.push(start);
    while (!queue.empty()) {
      auto current = queue.front();
      queue.pop();
      for (auto& rel : adj[current]) {
        auto next = rel->getSrcNodeName() == current ? rel->getDstNodeName()
                                                     : rel->getSrcNodeName();
        if (nodes.insert(next).second) {
          queue.push(next);
        }
      }
    }
    return nodes;
  };

  auto prefixNodes = collectComponent(anchorNode->getUniqueName());
  if (prefixNodes.empty() || prefixNodes.contains(restEndpoint->getUniqueName())) {
    return;
  }

  auto projectionDeps = collectProjectionDependencies(queryPart);
  for (auto& nodeName : prefixNodes) {
    if (nodeName != anchorNode->getUniqueName() && projectionDeps.contains(nodeName)) {
      return;
    }
  }

  QueryGraph prefixGraph;
  QueryGraph restGraph;
  bool hasPrefixRel = false;
  bool hasRestRel = false;
  std::unordered_set<std::string> prefixRelNames;
  std::unordered_set<std::string> restRelNames;
  std::unordered_set<std::string> restNodeNames;
  std::vector<std::shared_ptr<RelExpression>> restRels;
  restRels.push_back(bridgeRel);
  restRelNames.insert(bridgeRel->getUniqueName());
  restNodeNames.insert(bridgeRel->getSrcNodeName());
  restNodeNames.insert(bridgeRel->getDstNodeName());
  for (auto& rel : queryGraph.getQueryRels()) {
    if (rel == nullptr) {
      continue;
    }
    const auto srcInPrefix = prefixNodes.contains(rel->getSrcNodeName());
    const auto dstInPrefix = prefixNodes.contains(rel->getDstNodeName());
    if (rel->getUniqueName() == bridgeRel->getUniqueName()) {
      hasRestRel = true;
      continue;
    }
    if (srcInPrefix && dstInPrefix) {
      if (projectionDeps.contains(rel->getUniqueName())) {
        return;
      }
      prefixRelNames.insert(rel->getUniqueName());
      addRelAndEndpoints(prefixGraph, rel);
      hasPrefixRel = true;
      continue;
    }
    if (srcInPrefix != dstInPrefix) {
      return;
    }
    restRels.push_back(rel);
    restRelNames.insert(rel->getUniqueName());
    restNodeNames.insert(rel->getSrcNodeName());
    restNodeNames.insert(rel->getDstNodeName());
    hasRestRel = true;
  }

  if (!hasPrefixRel || !hasRestRel) {
    return;
  }

  std::shared_ptr<Expression> prefixPredicate;
  std::shared_ptr<Expression> restPredicate;
  if (matchClause.hasPredicate()) {
    auto exprBinder = binder->getExpressionBinder();
    auto appendPredicate = [&](std::shared_ptr<Expression>& target,
                               const std::shared_ptr<Expression>& conjunct) {
      target = target == nullptr
                   ? conjunct
                   : exprBinder->combineBooleanExpressions(ExpressionType::AND,
                                                           target, conjunct);
    };
    for (auto& conjunct : matchClause.getConjunctivePredicates()) {
      auto deps = collectDependentVarNames(conjunct);
      bool hasPrefixOnlyDep = false;
      bool hasRestOnlyDep = false;
      bool hasSharedAnchorDep = false;
      for (auto& dep : deps) {
        const auto inPrefix = prefixNodes.contains(dep) || prefixRelNames.contains(dep);
        const auto inRest = restNodeNames.contains(dep) || restRelNames.contains(dep);
        if (inPrefix && inRest) {
          hasSharedAnchorDep = true;
        } else if (inPrefix) {
          hasPrefixOnlyDep = true;
        } else if (inRest) {
          hasRestOnlyDep = true;
        } else {
          return;
        }
      }
      if (hasPrefixOnlyDep && hasRestOnlyDep) {
        return;
      }
      if (hasPrefixOnlyDep || (!hasRestOnlyDep && hasSharedAnchorDep)) {
        appendPredicate(prefixPredicate, conjunct);
      } else {
        appendPredicate(restPredicate, conjunct);
      }
    }
  }

  binder->markVariadicAnchorSplitCandidate();
  if (!binder->isVariadicAnchorSplitEnabled()) {
    return;
  }

  QueryGraphCollection prefixCollection;
  prefixCollection.addAndMergeQueryGraphIfConnected(std::move(prefixGraph));
  prefixCollection.finalize();
  NormalizedQueryPart prePart;
  auto prefixMatch = std::make_unique<BoundMatchClause>(
      std::move(prefixCollection), matchClause.getMatchClauseType());
  prefixMatch->setPredicate(std::move(prefixPredicate));
  prePart.addReadingClause(std::move(prefixMatch));
  BoundProjectionBody projectionBody(true /* distinct */);
  expression_vector projectionExprs;
  projectionExprs.push_back(anchorNode);
  projectionBody.setProjectionExpressions(std::move(projectionExprs));
  prePart.setProjectionBody(std::move(projectionBody));

  for (auto& rel : restRels) {
    addRelAndEndpoints(restGraph, rel);
  }
  queryGraph = std::move(restGraph);
  matchClause.setPredicate(std::move(restPredicate));
  pendingPreQueryPart.emplace(std::move(prePart));
  LOG(INFO) << "Staged selective variadic anchor split on "
            << anchorNode->getVariableName();
}

void RewriterV4::variadicRelIndexRewrite(NormalizedQueryPart& queryPart,
                                         BoundMatchClause& matchClause,
                                         PatternIR& nodesIR,
                                         catalog::IndexCatalogEntry& indexEntry) {
  (void)queryPart;
  if (binder == nullptr) {
    THROW_INDEX_EXCEPTION(
        "Rewriter requires a Binder to rewrite variadic relationship indexes.");
  }

  auto& indexInfo =
      indexEntry.getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto& indexIR = indexInfo.getPatternIR();
  NEUG_ASSERT(indexIR.nodesInfo.size() == 2);
  NEUG_ASSERT(indexIR.nodesInfo[0].matchedIdx != UINT64_MAX &&
              indexIR.nodesInfo[1].matchedIdx != UINT64_MAX);

  auto queryGraph =
      matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
  const auto& querySrcUnique =
      nodesIR.nodesInfo[indexIR.nodesInfo[0].matchedIdx].uniqName;
  const auto& queryDstUnique =
      nodesIR.nodesInfo[indexIR.nodesInfo[1].matchedIdx].uniqName;
  auto srcIt = queryGraph->queryNodeNameToPosMap.find(querySrcUnique);
  auto dstIt = queryGraph->queryNodeNameToPosMap.find(queryDstUnique);
  NEUG_ASSERT(srcIt != queryGraph->queryNodeNameToPosMap.end() &&
              dstIt != queryGraph->queryNodeNameToPosMap.end());

  auto querySrcNode = queryGraph->getQueryNode(srcIt->second);
  auto queryDstNode = queryGraph->getQueryNode(dstIt->second);
  uint32_t varLengthRelPos = UINT32_MAX;
  std::shared_ptr<RelExpression> varLengthRel;
  for (auto i = 0u; i < queryGraph->getNumQueryRels(); ++i) {
    auto rel = queryGraph->getQueryRel(i);
    if (((rel->getSrcNode() == querySrcNode &&
          rel->getDstNode() == queryDstNode) ||
         (rel->getSrcNode() == queryDstNode &&
          rel->getDstNode() == querySrcNode)) &&
        rel->getRecursiveInfo() != nullptr) {
      varLengthRelPos = i;
      varLengthRel = rel;
      break;
    }
  }
  NEUG_ASSERT(varLengthRel != nullptr);

  auto relEntries = binder->bindRelTableEntries({indexInfo.tableName});
  auto replacementSource = varLengthRel->getSrcNode();
  auto replacementDestination = varLengthRel->getDstNode();
  auto replacementDirection = varLengthRel->getDirectionType();
  if (!indexInfo.getSrcNodeUniqueName().empty()) {
    const auto coverage = orderedRecursiveCoverage(
        indexInfo, indexIR, *queryGraph, clientContext);
    NEUG_ASSERT(coverage.has_value());
    relEntries = coverage->tables;
    replacementSource = coverage->src;
    replacementDestination = coverage->dst;
    replacementDirection = RelDirectionType::SINGLE;
  }
  auto rewrittenRel = binder->createNonRecursiveQueryRel(
      varLengthRel->getVariableName(), relEntries, replacementSource,
      replacementDestination, replacementDirection);
  rewrittenRel->setLeftNode(replacementSource);
  rewrittenRel->setRightNode(replacementDestination);

  auto oldUniqueName = varLengthRel->getUniqueName();
  queryGraph->queryRels[varLengthRelPos] = rewrittenRel;
  queryGraph->queryRelNameToPosMap.erase(oldUniqueName);
  queryGraph->queryRelNameToPosMap[rewrittenRel->getUniqueName()] =
      varLengthRelPos;

  stageSelectiveVariadicAnchorSplit(queryPart, matchClause, *queryGraph,
                                    rewrittenRel);

  visitedNodeUniqNames.insert(oldUniqueName);
  visitedNodeUniqNames.insert(rewrittenRel->getUniqueName());
}

void RewriterV4::relIndexRewrite(NormalizedQueryPart& queryPart,
                                  BoundMatchClause& matchClause,
                                  PatternIR& nodesIR,
                                  catalog::IndexCatalogEntry& indexEntry) {
  (void)queryPart;
  (void)nodesIR;
  auto& indexInfo = indexEntry.getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto& indexIR = indexInfo.getPatternIR();
  auto indexNodesInfoCopy = indexIR.nodesInfo;
  auto& indexNodesInfo = indexNodesInfoCopy;
  auto patternGraph = matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
  std::vector<bool> markedDelete(patternGraph->getNumQueryRels(), false);
  // Consume the verified relationship mapping, including parallel edges and
  // incoming traversals. Matching only endpoint pairs can delete the wrong
  // edge or leave one of the materialized source edges dangling.
  for (const auto& indexRel : indexIR.relsInfo) {
    if (indexRel.matchedIdx == UINT64_MAX ||
        indexRel.matchedIdx >= nodesIR.relsInfo.size()) continue;
    const auto& name = nodesIR.relsInfo[indexRel.matchedIdx].uniqName;
    const auto local = patternGraph->queryRelNameToPosMap.find(name);
    if (local != patternGraph->queryRelNameToPosMap.end() &&
        local->second < markedDelete.size()) {
      markedDelete[local->second] = true;
    }
  }

  QueryGraph graph;
  for (size_t i = 0; i < patternGraph->getNumQueryRels(); i++) {
    if (markedDelete[i]) {
      continue;
    }
    auto rel = patternGraph->getQueryRel(i);
    addRelAndEndpoints(graph, rel);
  }

  auto* catalog = clientContext->getCatalog();
  auto* transaction = clientContext->getTransaction();
  auto endpointNodes = collectMatchedFillEndpointNodes(
      *patternGraph, indexInfo, indexNodesInfo);
  std::shared_ptr<RelExpression> targetRel;
  std::shared_ptr<RelExpression> aggregateTargetRel;
  const bool independentProjectionOccurrence =
      hasOrderedDerivedRelEndpoints(indexInfo, clientContext) &&
      indexInfo.getTargetColumns().empty();
  if (endpointNodes.size() == 2 && independentProjectionOccurrence) {
    // A row-preserving projection contains one relationship per source row.
    // Two disjoint source occurrences between the same retained endpoints
    // still form a bag join (m*m rows), so they need two independent scans.
    // Reusing an earlier scan by endpoint identity would silently turn this
    // into m rows. Aggregate carriers use their separate keyed-value rules.
    targetRel = synthesizeFillRelExpression(
        binder, clientContext, indexInfo, endpointNodes, /*endpointsOnly=*/true);
    if (targetRel != nullptr && !additionalFillTables.empty()) {
      auto entries = targetRel->getEntries();
      for (const auto& table : additionalFillTables)
        if (std::find(entries.begin(), entries.end(), table.entry) == entries.end())
          entries.push_back(table.entry);
      targetRel->setEntries(std::move(entries));
    }
    relExpressions.push_back(targetRel);
    addRelAndEndpoints(graph, targetRel);
  } else if (endpointNodes.size() == 2) {
    // Prefer the relationship from this MATCH clause. The same endpoint
    // variables can have another relationship of the same type in an earlier
    // clause; reusing that expression would leave this clause's alias dangling.
    targetRel = findExistingFillRelExpression(
        patternGraph->queryRels, indexInfo, endpointNodes, relLabels);

    // If the same filled relationship is already scanned by a mandatory
    // MATCH in this query part, bind the aggregate property to that scan. A
    // property slot introduced only in an OPTIONAL clause whose endpoints are
    // already bound is not materialized by the execution context.
    for (uint32_t clauseIdx = 0;
         clauseIdx < queryPart.getNumReadingClause() &&
         aggregateTargetRel == nullptr;
         ++clauseIdx) {
      auto* clause = queryPart.getReadingClause(clauseIdx);
      if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
        continue;
      }
      auto& otherMatch = clause->cast<BoundMatchClause>();
      if (&otherMatch == &matchClause ||
          otherMatch.getMatchClauseType() != MatchClauseType::MATCH) {
        continue;
      }
      auto* collection = otherMatch.getQueryGraphCollection();
      for (uint32_t graphIdx = 0;
           graphIdx < collection->getNumQueryGraphs() &&
           aggregateTargetRel == nullptr;
           ++graphIdx) {
        auto* otherGraph = collection->getQueryGraph(graphIdx);
        aggregateTargetRel = findExistingFillRelExpression(
            otherGraph->queryRels, indexInfo, endpointNodes, relLabels);
      }
    }
    if (aggregateTargetRel == nullptr) {
      aggregateTargetRel = findExistingFillRelExpression(
          relExpressions, indexInfo, endpointNodes, relLabels);
    }
    if (targetRel == nullptr) {
      targetRel = findExistingFillRelExpression(
          graph.queryRels, indexInfo, endpointNodes, relLabels);
    }
    if (targetRel == nullptr && aggregateTargetRel == nullptr) {
      targetRel = findExistingFillRelExpression(
          relExpressions, indexInfo, endpointNodes, relLabels);
      if (targetRel == nullptr || targetRel->getVariableName().empty()) {
        targetRel = synthesizeFillRelExpression(
            binder, clientContext, indexInfo, endpointNodes);
        if (targetRel != nullptr && !additionalFillTables.empty()) {
          auto entries = targetRel->getEntries();
          for (const auto& table : additionalFillTables) {
            if (std::find(entries.begin(), entries.end(), table.entry) == entries.end()) {
              entries.push_back(table.entry);
            }
          }
          targetRel->setEntries(std::move(entries));
        }
        relExpressions.push_back(targetRel);
      }
      addRelAndEndpoints(graph, targetRel);
    }
    // Reusing an expression does not preserve its scan. A local FILL target
    // may have been removed together with the materialized interaction graph.
    if (targetRel != nullptr &&
        !graph.queryRelNameToPosMap.contains(targetRel->getUniqueName())) {
      addRelAndEndpoints(graph, targetRel);
    }
  }
  if (aggregateTargetRel == nullptr) {
    aggregateTargetRel = targetRel;
  }
  if (aggregateTargetRel != nullptr) {
    for (auto& target : propertyRewriteTargets) {
      if (target.first->expressionType != ExpressionType::AGGREGATE_FUNCTION) {
        continue;
      }
      target.second.newVarUniqueName = aggregateTargetRel->getUniqueName();
      target.second.newVarRawName = aggregateTargetRel->getVariableName().empty()
          ? aggregateTargetRel->getUniqueName()
          : aggregateTargetRel->getVariableName();
      target.second.directionTargetRel = aggregateTargetRel;
    }
  }

  std::vector<std::shared_ptr<NodeExpression>> nodeTables;
  if (graph.queryNodes.empty() && aggregateTargetRel == nullptr) {
      NEUG_ASSERT(UINT32_MAX != indexInfo.srcTableId && UINT32_MAX != indexInfo.dstTableId);
      nodeTables =
          collectMatchedFillEndpointNodes(*patternGraph, indexInfo, indexNodesInfo);
      if (nodeTables.empty()) {
        for (auto& node : patternGraph->getQueryNodes()) {
            const auto& tableIDs = node->getTableIDs();
            if (!tableIDs.empty() &&
                (tableIDs[0] == indexInfo.srcTableId ||
                 tableIDs[0] == indexInfo.dstTableId)) {
                nodeTables.push_back(node);
            }
        }
      }
      NEUG_ASSERT(nodeTables.size() == 2);
      auto currentRels = patternGraph->getQueryRels();
      auto existingRel = findExistingFillRelExpression(
          currentRels, indexInfo, nodeTables, relLabels);
      if (existingRel != nullptr) {
          addRelAndEndpoints(graph, existingRel);
      } else {
          auto syntheticRel =
              synthesizeFillRelExpression(binder, clientContext, indexInfo,
                                          nodeTables);
          addRelAndEndpoints(graph, syntheticRel);
          for (auto & target : propertyRewriteTargets) {
            if (target.first->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
              NEUG_ASSERT(target.second.newVarRawName == "" && target.second.newVarUniqueName == "");
              target.second.newVarUniqueName = syntheticRel->getUniqueName();
              target.second.newVarRawName = syntheticRel->getVariableName();
            }
          }
          relExpressions.push_back(syntheticRel);
      }
  }
  for (auto &pr : patternGraph->queryNodeNameToPosMap) {
      visitedNodeUniqNames.insert(pr.first);
  }
  for (auto &pr : patternGraph->queryRelNameToPosMap) {
      visitedNodeUniqNames.insert(pr.first);
  }
  *patternGraph = std::move(graph);
}

void RewriterV4::rewritePropertyExpression(catalog::IndexCatalogEntry* entry) {
  if (expressionsToRewrite.empty() || propertyRewriteTargets.empty()) {
    return;
  }

  auto& indexInfo = entry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto fillTable = getFillTableContext(indexInfo);
  if (!fillTable.has_value()) {
    return;
  }

  for (auto& iter : expressionsToRewrite) {
    auto& expr = iter.second;
    if (!expr || expr->expressionType != ExpressionType::PROPERTY) {
      continue;
    }
    auto* propExpr = expr->ptrCast<PropertyExpression>();
    if (propExpr == nullptr || isInternalPatternProperty(*propExpr)) {
      continue;
    }
    auto it = propertyRewriteTargets.find(expr.get());
    if (it == propertyRewriteTargets.end()) {
      continue;
    }
    const auto oldUniqueName = propExpr->getUniqueName();
    const auto oldAlias = propExpr->hasAlias() ? propExpr->getAlias() : "";
    const auto& target = it->second;

    propExpr->setUniqueVarName(target.newVarUniqueName);
    propExpr->setRawVariableName(target.newVarRawName);
    propExpr->setPropertyName(target.newPropertyName);

    propExpr->dataType =
        fillTable->entry->getProperty(target.newPropertyName).getType().copy();

    common::table_id_map_t<SingleLabelPropertyInfo> infos;
    infos.insert({fillTable->tableID,
                  SingleLabelPropertyInfo(true /* exists */,
                                          false /* isPrimaryKey */)});
    for (const auto& additional : additionalFillTables) {
      if (additional.tableID != fillTable->tableID &&
          additional.entry->containsProperty(target.newPropertyName) &&
          additional.entry->getProperty(target.newPropertyName).getType() ==
              propExpr->dataType) {
        infos.insert({additional.tableID,
                      SingleLabelPropertyInfo(true /* exists */,
                                              false /* isPrimaryKey */)});
      }
    }
    propExpr->setInfos(std::move(infos));
    // Keep the logical output identity (and therefore the unaliased wire
    // name), while the typed property still addresses the physical carrier.
    propExpr->setUniqueName(oldUniqueName);

    if (!oldAlias.empty()) {
      propExpr->setAlias(oldAlias);
    }

    uniqueNameRewriteMap[oldUniqueName] = expr;
    if (!oldAlias.empty()) {
      uniqueNameRewriteMap[oldAlias] = expr;
    }
  }
}

void RewriterV4::applyIndexExpressionRewrites(catalog::IndexCatalogEntry* entry,
                                              BoundMatchClause& matchClause,
                                              NormalizedQueryPart& queryPart) {
  projectionPredicateAnchorNodes.clear();
  if (propertyRewriteTargets.empty()) {
    return;
  }

  auto& indexInfo = entry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto fillTable = getFillTableContext(indexInfo);
  if (!fillTable.has_value()) {
    return;
  }

  // A single ungrouped COUNT(*) is a linear total: absent prefix rows
  // contribute zero, and adding zero-weight suffix rows cannot create groups.
  // Keep the original guards for grouped, optional, or mixed aggregates.
  const auto* countBody = queryPart.hasProjectionBody()
      ? queryPart.getProjectionBody() : nullptr;
  bool linearGlobalCount = countBody != nullptr &&
      countBody->getGroupByExpressions().empty() &&
      countBody->getProjectionExpressions().size() == 1 &&
      countBody->getAggregateExpressions().size() == 1 &&
      !countBody->isDistinct() && !queryPart.hasUpdatingClause();
  if (linearGlobalCount) {
    const auto projection = countBody->getProjectionExpressions()[0];
    const auto aggregate = countBody->getAggregateExpressions()[0];
    linearGlobalCount = projection && aggregate &&
        projection->getUniqueName() == aggregate->getUniqueName() &&
        aggregate->expressionType == ExpressionType::AGGREGATE_FUNCTION &&
        aggregate->constPtrCast<AggregateFunctionExpression>()->getFunction().name == "COUNT_STAR" &&
        !aggregate->constPtrCast<AggregateFunctionExpression>()->isDistinct();
  }
  for (common::idx_t i = 0; linearGlobalCount && i < queryPart.getNumReadingClause(); ++i) {
    const auto* clause = queryPart.getReadingClause(i);
    linearGlobalCount = clause->getClauseType() == ClauseType::MATCH &&
        clause->constPtrCast<BoundMatchClause>()->getMatchClauseType() == MatchClauseType::MATCH;
  }

  std::unordered_set<std::string> erasedAggregateUniqueNames;
  std::vector<std::tuple<std::string, std::shared_ptr<NodeExpression>,
                         std::shared_ptr<Expression>>>
      nonzeroCountPreProjectionPredicates;
  expression_vector replacementAggregateExpressions;
  const ExpressionRewriteRule rewriteRule = [&](std::shared_ptr<Expression>& expr) -> bool {
    if (!expr) {
      return true;
    }
    if (expr->expressionType == ExpressionType::PROPERTY &&
        !propertyRewriteTargets.contains(expr.get())) {
      // GROUP BY and ORDER BY may hold copies rather than the exact property
      // object projected above. Rewrite by the preserved bound identity too.
      const auto replacement = uniqueNameRewriteMap.find(expr->getUniqueName());
      if (replacement != uniqueNameRewriteMap.end() &&
          replacement->second != expr) {
        expr = deepCopyShared(replacement->second);
        return true;
      }
    }

    if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
      auto it = propertyRewriteTargets.find(expr.get());
      if (it != propertyRewriteTargets.end()) {
        auto aggregateFunctionName =
            expr->constPtrCast<AggregateFunctionExpression>()
                ->getFunction()
                .name;
        const bool originalDistinct = expr->constPtrCast<AggregateFunctionExpression>()->isDistinct();
        std::transform(aggregateFunctionName.begin(),
                       aggregateFunctionName.end(),
                       aggregateFunctionName.begin(), [](unsigned char c) {
                         return static_cast<char>(std::toupper(c));
                       });
        const auto oldUniqueName = expr->getUniqueName();
        const auto oldAlias = expr->hasAlias() ? expr->getAlias() : std::string{};
        const auto oldParsedName = expr->getParsedName();
        const auto oldRawVars = expr->getRawNameVariables();
        erasedAggregateUniqueNames.insert(oldUniqueName);
        auto& target = it->second;
        std::shared_ptr<RelExpression> targetRel;
        if (target.newVarRawName.empty()) {
          bool found{false};
          for (size_t k = 0; k < matchClause.getQueryGraphCollection()->getNumQueryGraphs() && !found; ++k) {
            auto graph = matchClause.getQueryGraphCollection()->getQueryGraph(k);
            for (auto node : graph->queryNodes) {
              if (node->getSingleEntry()->containsProperty(target.newPropertyName)) {
                target.newVarRawName = node->getVariableName();
                target.newVarUniqueName = node->getUniqueName();
                found = true;
                break;
              }
            }
            if (found) {
              break;
            }
            for (auto rel : graph->queryRels) {
              if (rel->getSingleEntry()->containsProperty(target.newPropertyName)) {
                target.newVarRawName = rel->getVariableName();
                target.newVarUniqueName = rel->getUniqueName();
                targetRel = rel;
                found = true;
                break;
              }
            }
          }
        } else if (target.directionAwareSameLabelRel) {
          for (size_t k = 0;
               k < matchClause.getQueryGraphCollection()->getNumQueryGraphs() &&
               targetRel == nullptr;
               ++k) {
            auto graph = matchClause.getQueryGraphCollection()->getQueryGraph(k);
            for (auto rel : graph->queryRels) {
              if (rel != nullptr &&
                  rel->getUniqueName() == target.newVarUniqueName) {
                targetRel = rel;
                break;
              }
            }
          }
          if (targetRel == nullptr) {
            targetRel = target.directionTargetRel;
          }
        }
        if (target.newVarRawName.empty() || target.newVarUniqueName.empty()) {
          THROW_INDEX_EXCEPTION(
              "Cannot resolve rewrite target for aggregate expression: " +
              oldUniqueName);
        }
        std::shared_ptr<Expression> replacement;
        if (indexInfo.fillType == FillEntryType::NODE ||
            !additionalFillTables.empty()) {
          replacement = makeFillPropertyExpression(*fillTable, target);
        } else {
          replacement = makeDirectionAwareRelPropertyExpression(
              binder, fillTable->entry, fillTable->tableID,
              target.newVarUniqueName, target.newVarRawName,
              target.newPropertyName, target.forwardPropertyName,
              target.reversePropertyName, target.directionAwareSameLabelRel,
              targetRel, target.directionReferenceNodeUniqueName,
              target.directionReferenceNodeRawName);
        }
        const auto nodeSourceRows = [&]() -> std::shared_ptr<Expression> {
          const auto rowCountColumn =
              fill::FillIndexDefinition(indexInfo).sourceRowCountColumn(
                  catalog::resolveFillTargetTable(indexInfo, *clientContext));
          std::shared_ptr<Expression> rowCount;
          if (!rowCountColumn.empty()) {
            if (target.targetNode->hasPropertyExpression(rowCountColumn)) {
              rowCount =
                  target.targetNode->getPropertyExpression(rowCountColumn);
            } else if (auto* table = catalog::resolveFillTargetTable(
                           indexInfo, *clientContext);
                       table != nullptr &&
                       table->containsProperty(rowCountColumn) &&
                       table->getProperty(rowCountColumn)
                               .getType()
                               .getLogicalTypeID() == LogicalTypeID::INT64) {
              // The internal row-count state is not bound on the query node.
              rowCount = makeFillPropertyExpressionImpl(
                  table, table->getTableID(),
                  target.targetNode->getUniqueName(),
                  target.targetNode->getVariableName(), rowCountColumn);
            }
          }
          return rowCount;
        };
        bool preserveEmptySumNull = false;
        // A stored SUM defaults to zero for a key whose OPTIONAL source has no
        // row, whereas Cypher SUM over that source is NULL. Restore NULL from
        // the FILL's source row count before the aggregate is composed with
        // later parts (e.g. FinBench TCR7's in/out ratio).
        if (aggregateFunctionName == "SUM" &&
            indexInfo.fillType == FillEntryType::NODE &&
            target.countAggregateOperand == nullptr &&
            matchClause.getMatchClauseType() ==
                MatchClauseType::OPTIONAL_MATCH) {
          const auto countColumn =
              fill::FillIndexDefinition(indexInfo).sourceRowCountColumn(
                  fillTable->entry);
          if (!countColumn.empty()) {
            auto countValue = makeFillPropertyExpressionImpl(
                fillTable->entry, fillTable->tableID,
                target.newVarUniqueName, target.newVarRawName, countColumn);
            auto zero = binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}));
            auto isEmpty = binder->getExpressionBinder()->bindComparisonExpression(
                ExpressionType::EQUALS, expression_vector{std::move(countValue), std::move(zero)});
            auto missing = binder->getExpressionBinder()->createLiteralExpression(
                Value::createNullValue(replacement->getDataType()));
            auto guarded = std::make_shared<CaseExpression>(replacement->getDataType().copy(),
                std::move(replacement), oldUniqueName + "_empty_source_null");
            guarded->addCaseAlternative(std::move(isEmpty), std::move(missing));
            replacement = std::move(guarded);
            preserveEmptySumNull = true;
          }
        }
        auto replacementRawVars = target.newVarRawName.empty()
            ? oldRawVars
            : std::vector<std::string>{target.newVarRawName};
        const bool countBackedAggregate = target.countAggregateOperand != nullptr;
        const bool weightedSum = countBackedAggregate && aggregateFunctionName == "SUM" && !originalDistinct;
        const bool countNonNull = countBackedAggregate && aggregateFunctionName == "COUNT" && !originalDistinct;
        // Keep the unmultiplied count for the mandatory-presence predicate.
        // f may be zero or NULL even when the original region has real rows.
        // An unmatched anchor retains its declared public property default.
        // Use the private entry state to distinguish it from a stored count.
        std::shared_ptr<Expression> countPresence;
        if (indexInfo.fillType == FillEntryType::NODE && target.targetNode &&
            (aggregateFunctionName == "COUNT" || aggregateFunctionName == "COUNT_STAR" || countBackedAggregate) &&
            !indexInfo.getRowCountColumn().empty()) {
          const auto& property = fillTable->entry->getProperty(target.newPropertyName);
          if (property.defaultExpr && property.defaultExpr->getExpressionType() == ExpressionType::LITERAL) {
            const auto declared = property.defaultExpr->constCast<parser::ParsedLiteralExpression>().getValue();
            if (!declared.isNull() && declared.getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
                declared.getValue<int64_t>() != 0)
              countPresence = nodeSourceRows();
          }
          if (countPresence && (matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH ||
                                queryPart.getProjectionBody()->getGroupByExpressions().empty())) {
            auto zero = binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}));
            auto empty = binder->getExpressionBinder()->bindComparisonExpression(
                ExpressionType::EQUALS, {countPresence, zero});
            auto guarded = std::make_shared<CaseExpression>(replacement->getDataType().copy(),
                replacement, oldUniqueName + "_count_entry");
            guarded->addCaseAlternative(empty, zero);
            replacement = guarded;
          }
        }
        auto preAggregateValue = deepCopyShared(replacement);
        const bool directGlobalCount = linearGlobalCount &&
            aggregateFunctionName == "COUNT_STAR" &&
            indexInfo.fillType == FillEntryType::NODE;
        // A presence conjunct on an ungrouped count rewrite pays off only
        // when the plan can start at the fill node and prune its scan;
        // evaluated late, it is a general per-row filter on expanded rows.
        const bool fillAnchorable = directGlobalCount &&
            target.targetNode != nullptr &&
            makeFillAnchorJoinHint(*matchClause.getQueryGraphCollection(),
                                   target.targetNode) != nullptr;
        const bool presenceAdded = fillAnchorable;
        if (globalCountProductProof && oldUniqueName == globalCountProductProof->aggregateUniqueName) {
          bool publicCount = false;
          for (size_t column = 0; column < indexInfo.getTargetColumns().size(); ++column)
            publicCount |= indexInfo.getTargetColumns()[column] == target.newPropertyName &&
                           isPublicRowCount(indexInfo, column);
          const bool first = globalCountProductProof->factors.empty() && directGlobalCount && !countBackedAggregate;
          const bool next = weightedSum &&
              matchesCountProduct(target.countAggregateOperand, globalCountProductProof->factors);
          if (indexInfo.fillType == FillEntryType::NODE && !indexInfo.usesWorkloadCompatibility() &&
              additionalFillTables.empty() && publicCount && !originalDistinct &&
              replacement->expressionType == ExpressionType::PROPERTY && (first || next)) {
            globalCountProductProof->factors.push_back(deepCopyShared(replacement));
          } else {
            globalCountProductProof.reset();
          }
        }
        if (countBackedAggregate) {
          if (weightedSum) {
            replacement = binder->getExpressionBinder()->bindScalarFunctionExpression(
                expression_vector{deepCopyShared(target.countAggregateOperand), std::move(replacement)}, "*");
          } else if (countNonNull) {
            auto isNull = binder->getExpressionBinder()->bindNullOperatorExpression(
                ExpressionType::IS_NULL, expression_vector{deepCopyShared(target.countAggregateOperand)});
            const auto unique = "idx_nonnull_count(" + target.countAggregateOperand->getUniqueName() +
                "," + replacement->getUniqueName() + ")";
            auto value = std::make_shared<CaseExpression>(replacement->getDataType().copy(),
                                                         std::move(replacement), unique);
            auto zero = Value(int64_t{0});
            value->addCaseAlternative(std::move(isNull),
                std::make_shared<LiteralExpression>(zero, zero.toString()));
            // The mandatory count-presence predicate makes this operand
            // non-NULL. SUM therefore preserves COUNT's empty-input zero.
            replacement = std::move(value);
          } else if (aggregateFunctionName != "AVG") {
            // MIN/MAX and COUNT(DISTINCT) see the same value set when
            // duplicate rows collapse. Their count is used only for presence.
            replacement = deepCopyShared(target.countAggregateOperand);
          }
          for (const auto& name : oldRawVars)
            if (std::find(replacementRawVars.begin(), replacementRawVars.end(), name) == replacementRawVars.end())
              replacementRawVars.push_back(name);
        } else if (!preserveEmptySumNull && !directGlobalCount && (!target.completePairDistinctCount ||
            aggregateFunctionName == "COUNT" || aggregateFunctionName == "COUNT_STAR") &&
            (indexInfo.fillType == FillEntryType::NODE ||
            (indexInfo.fillType == FillEntryType::REL &&
             !target.directionAwareSameLabelRel))) {
          replacement = makeZeroIfNullExpression(binder, replacement);
        }
        if (directGlobalCount) {
          LOG(INFO) << "Simplified ungrouped node FILL COUNT to direct weighted SUM";
        }
        if (matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH &&
            matchClause.hasPredicate()) {
          const bool count = aggregateFunctionName == "COUNT" || aggregateFunctionName == "COUNT_STAR";
          auto missing = binder->getExpressionBinder()->createLiteralExpression(
              count ? Value(int64_t{0}) : Value::createNullValue(replacement->getDataType()));
          const auto& original = expr->constCast<AggregateFunctionExpression>();
          if (!count && original.getNumChildren() == 1 &&
              original.getChild(0)->expressionType == ExpressionType::CASE_ELSE)
            missing = deepCopyShared(original.getChild(0)->constCast<CaseExpression>().getElseExpression());
          auto guarded = std::make_shared<CaseExpression>(replacement->getDataType().copy(),
              missing, oldUniqueName + "_fill_optional_guard");
          guarded->addCaseAlternative(deepCopyShared(matchClause.getPredicate()), replacement);
          replacement = guarded;
        }
        if (target.retainedFactor != nullptr) {
          // SUM(A * Z): each residual row contributes Z times its stored SUM(A).
          replacement = binder->getExpressionBinder()->bindScalarFunctionExpression(
              expression_vector{deepCopyShared(target.retainedFactor), std::move(replacement)}, "*");
          LOG(INFO) << "Applied SUM retained-factor rule: " << oldUniqueName;
        }
        const bool retainedAverage = aggregateFunctionName == "AVG" &&
            countBackedAggregate && !target.averageFromSumAndRows;
        if (target.averageFromSumAndRows || retainedAverage) {
          // The private FILL row-count state counts materialized groups, not
          // AVG's non-NULL input rows. Divide by the proved public count.
          // Keep both values as aggregates after the covered path is removed.
          auto rowValue = target.averageFromSumAndRows
              ? makeFillPropertyExpressionImpl(fillTable->entry, fillTable->tableID,
                  target.newVarUniqueName, target.newVarRawName, target.averageCountColumn)
              : deepCopyShared(replacement);
          if (retainedAverage) {
            auto isNull = binder->getExpressionBinder()->bindNullOperatorExpression(
                ExpressionType::IS_NULL,
                expression_vector{deepCopyShared(target.countAggregateOperand)});
            auto nonNullRows = std::make_shared<CaseExpression>(
                rowValue->getDataType().copy(), std::move(rowValue),
                oldUniqueName + "_nonnull_average_rows");
            auto zeroRows = binder->getExpressionBinder()->createLiteralExpression(
                Value(int64_t{0}));
            nonNullRows->addCaseAlternative(std::move(isNull), std::move(zeroRows));
            rowValue = std::move(nonNullRows);
            replacement = binder->getExpressionBinder()->bindScalarFunctionExpression(
                expression_vector{deepCopyShared(target.countAggregateOperand),
                                  std::move(replacement)}, "*");
          }
          auto sumValue = makeValueAggregateExpression(
              clientContext, std::move(replacement), "", "", {}, "SUM");
          auto rowTotal = makeValueAggregateExpression(
              clientContext, std::move(rowValue), "", "", {}, "SUM");
          auto sumRef = makeProjectionAliasReference(*sumValue, sumValue->Expression::getUniqueName());
          auto rowsRef = makeProjectionAliasReference(*rowTotal, rowTotal->Expression::getUniqueName());
          replacementAggregateExpressions.push_back(sumValue);
          replacementAggregateExpressions.push_back(rowTotal);
          auto sumDouble = binder->getExpressionBinder()->forceCast(
              sumRef, LogicalType::DOUBLE());
          auto rowsDouble = binder->getExpressionBinder()->forceCast(
              rowsRef, LogicalType::DOUBLE());
          auto ratio = binder->getExpressionBinder()->bindScalarFunctionExpression(
              expression_vector{std::move(sumDouble), deepCopyShared(rowsDouble)}, "/");
          auto zero = binder->getExpressionBinder()->createLiteralExpression(Value(double{0}));
          auto empty = binder->getExpressionBinder()->bindComparisonExpression(
              ExpressionType::EQUALS,
              expression_vector{std::move(rowsDouble), std::move(zero)});
          auto nullValue = binder->getExpressionBinder()->createLiteralExpression(
              Value::createNullValue(ratio->getDataType()));
          auto guarded = std::make_shared<CaseExpression>(ratio->getDataType().copy(),
              std::move(ratio), oldUniqueName + "_avg_from_sum_and_rows");
          guarded->addCaseAlternative(std::move(empty), std::move(nullValue));
          replacement = std::move(guarded);
        } else {
          replacement = makeValueAggregateExpression(
              clientContext, replacement, oldAlias, oldParsedName,
              replacementRawVars, countBackedAggregate && !countNonNull ? aggregateFunctionName :
                  target.completePairDistinctCount ? "MAX" : "SUM",
              countBackedAggregate && originalDistinct);
        }
        const bool completeGlobalCount = target.completePairDistinctCount &&
            indexInfo.fillType == FillEntryType::NODE &&
            queryPart.getProjectionBody()->getGroupByExpressions().empty() &&
            (aggregateFunctionName == "COUNT" || aggregateFunctionName == "COUNT_STAR");
        if (completeGlobalCount) {
          // MAX over no carrier rows is NULL; the original global COUNT is 0.
          replacement->setUniqueName(oldUniqueName + "_materialized_group_value");
          replacement->setAlias("");
          replacementAggregateExpressions.push_back(replacement);
          auto value = makeProjectionAliasReference(*replacement, replacement->getUniqueName());
          replacement = makeZeroIfNullExpression(binder, std::move(value));
        }
        const bool zeroGuardedGlobalCount = directGlobalCount && presenceAdded &&
            !completeGlobalCount;
        if (zeroGuardedGlobalCount) {
          // The presence conjunct can empty the carrier that the eliminated
          // COUNT(*) still counted as zero; SUM over no rows is NULL.
          replacement->setUniqueName(oldUniqueName + "_direct_global_sum");
          replacement->setAlias("");
          replacementAggregateExpressions.push_back(replacement);
          auto value = makeProjectionAliasReference(*replacement, replacement->getUniqueName());
          replacement = makeZeroIfNullExpression(binder, std::move(value));
        }
        // WITH aliases can be referenced across several query parts. Keep
        // their bound identity for both node and relationship FILL aggregates.
        replacement->setUniqueName(oldUniqueName);
        if (!oldAlias.empty()) {
          replacement->setAlias(oldAlias);
          auto aliasRef = makeProjectionAliasReference(*replacement, oldAlias);
          uniqueNameRewriteMap[oldUniqueName] = aliasRef;
          uniqueNameRewriteMap[oldAlias] = aliasRef;
        }
        if (!target.averageFromSumAndRows && !retainedAverage &&
            !completeGlobalCount && !zeroGuardedGlobalCount)
          replacementAggregateExpressions.push_back(replacement);

        // A regular MATCH must not manufacture a zero-count group when the
        // eliminated pattern has no rows. OPTIONAL MATCH and SUM have
        // different zero-row semantics. A weighted SUM also requires source
        // presence, but keeps its operand NULL rather than replacing it by 0.
        // MIN/MAX also retain only anchors with at least one source row.
        const auto isCountAggregate = aggregateFunctionName == "COUNT" ||
                                      aggregateFunctionName == "COUNT_STAR";
        if ((((indexInfo.fillType == FillEntryType::NODE &&
               (isCountAggregate || countBackedAggregate)) ||
              (indexInfo.fillType == FillEntryType::REL && countBackedAggregate)) &&
             (!directGlobalCount || presenceAdded)) &&
            matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
            binder != nullptr) {
          auto zero = Value::createDefaultValue(preAggregateValue->getDataType());
          auto zeroExpr =
              std::make_shared<LiteralExpression>(zero, zero.toString());
          auto countValue = preAggregateValue;
          if (target.targetNode != nullptr) {
            // Public aggregate columns can keep a nonzero schema default
            // on anchors which never matched. Presence belongs to the FILL.
            countValue = countPresence ? countPresence :
                target.targetNode->getPropertyExpression(target.newPropertyName);
          }
          nonzeroCountPreProjectionPredicates.emplace_back(
              target.newVarUniqueName, target.targetNode,
              binder->getExpressionBinder()->bindComparisonExpression(
                  ExpressionType::NOT_EQUALS,
                  expression_vector{std::move(countValue),
                                    std::move(zeroExpr)}));
          if (globalCountProductProof && oldUniqueName == globalCountProductProof->aggregateUniqueName)
            globalCountProductProof->introducedPresencePredicates.insert(
                std::get<2>(nonzeroCountPreProjectionPredicates.back())->getUniqueName());
          if (directGlobalCount && presenceAdded && target.targetNode != nullptr) {
            pendingFillAnchorHints.push_back(
                {std::get<2>(nonzeroCountPreProjectionPredicates.back()),
                 target.targetNode});
          }
        } else if (!directGlobalCount && !isCountAggregate &&
                   !countBackedAggregate &&
                   indexInfo.fillType == FillEntryType::NODE &&
                   matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
                   target.targetNode != nullptr && binder != nullptr) {
          // A stored SUM/MIN/MAX value exists for every key, including keys
          // whose eliminated pattern has no rows (stored as the default). The
          // original mandatory MATCH produces no group for such a key, so
          // require the FILL row-count state to be nonzero.
          auto rowCount = nodeSourceRows();
          if (rowCount != nullptr) {
            auto zero = Value::createDefaultValue(rowCount->getDataType());
            auto zeroExpr =
                std::make_shared<LiteralExpression>(zero, zero.toString());
            nonzeroCountPreProjectionPredicates.emplace_back(
                target.newVarUniqueName, target.targetNode,
                binder->getExpressionBinder()->bindComparisonExpression(
                    ExpressionType::NOT_EQUALS,
                    expression_vector{std::move(rowCount),
                                      std::move(zeroExpr)}));
          } else {
            VLOG(1)
                << "FILL value aggregate without row-count state keeps keys "
                   "without source rows: "
                << target.newPropertyName;
          }
        } else if (indexInfo.fillType == FillEntryType::REL &&
                   !countBackedAggregate &&
                   matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
                   binder != nullptr &&
                   fill::FillIndexDefinition(indexInfo).host(
                       fillTable->tableID) == fill::HostKind::ExistingRel) {
          // Entry test psi (paper Sec. 4): an existing host edge whose
          // eliminated path has no match carries the default value, but the
          // original mandatory MATCH yields no row for it. Require the stored
          // row count (or the stored COUNT itself) to be nonzero. A relation
          // derived by FILL holds only edges with matches and needs no test.
          auto presence = makeRelEntryPresence(
              indexInfo, fillTable->entry, fillTable->tableID,
              target.newVarUniqueName, target.newVarRawName,
              target.directionAwareSameLabelRel ||
                  !additionalFillTables.empty(),
              aggregateFunctionName, preAggregateValue);
          if (presence != nullptr) {
            auto zero = Value::createDefaultValue(presence->getDataType());
            nonzeroCountPreProjectionPredicates.emplace_back(
                target.newVarUniqueName, nullptr,
                binder->getExpressionBinder()->bindComparisonExpression(
                    ExpressionType::NOT_EQUALS,
                    expression_vector{std::move(presence),
                                      std::make_shared<LiteralExpression>(
                                          zero, zero.toString())}));
          } else {
            LOG(WARNING) << "REL FILL value aggregate has no row-count state "
                            "for the entry test; hosts without source rows "
                            "are kept: "
                         << target.newPropertyName;
          }
        }

        if (zeroGuardedGlobalCount && globalCountProductProof &&
            globalCountProductProof->aggregateUniqueName == oldUniqueName) {
          // The CASE keeps the old output name; subsequent SUM rewrites
          // operate on its separately named accumulator.
          globalCountProductProof->aggregateUniqueName =
              replacementAggregateExpressions.back()->getUniqueName();
        }
        expr = std::move(replacement);
        return true;
      }
    }

    auto it = propertyRewriteTargets.find(expr.get());
    if (it != propertyRewriteTargets.end()) {
      const auto oldUniqueName = expr->getUniqueName();
      const auto oldAlias = expr->hasAlias() ? expr->getAlias() : std::string{};
      collectAggregateUniqueNames(expr, erasedAggregateUniqueNames);
      auto dependentVarNames = collectDependentVarNames(expr);
      erasedAggregateUniqueNames.insert(dependentVarNames.begin(),
                                        dependentVarNames.end());
      auto& target = it->second;
      if (target.newVarUniqueName == "") {
        auto val = Value(0.0);
        auto replacement = std::make_shared<LiteralExpression>(std::move(val), val.toString());
        if (!oldAlias.empty()) {
          replacement->setAlias(oldAlias);
        }

        uniqueNameRewriteMap[oldUniqueName] = replacement;
        if (!oldAlias.empty()) {
          uniqueNameRewriteMap[oldAlias] = replacement;
        }

        expr = std::move(replacement);
        return true;
      }

      auto replacement = makeFillPropertyExpression(*fillTable, target);
      replacement->setUniqueName(oldUniqueName);
      if (!oldAlias.empty()) {
        replacement->setAlias(oldAlias);
      }

      uniqueNameRewriteMap[oldUniqueName] = replacement;
      if (!oldAlias.empty()) {
        uniqueNameRewriteMap[oldAlias] = replacement;
      }

      expr = std::move(replacement);
      return true;
    }

    return false;
  };

  if (matchClause.hasPredicate()) {
    auto pred = matchClause.getPredicate();
    rewriteExpressionTree(pred, rewriteRule);
    matchClause.setPredicate(std::move(pred));
  }
  if (queryPart.hasProjectionBodyPredicate()) {
    auto pred = queryPart.getProjectionBodyPredicate();
    rewriteExpressionTree(pred, rewriteRule);
    queryPart.setProjectionBodyPredicate(pred);
  }
  if (queryPart.hasProjectionBody()) {
    auto* body = queryPart.getProjectionBodyUnsafe();
    auto proj = body->getProjectionExpressions();
    for (auto& e : proj) {
      rewriteExpressionTree(e, rewriteRule);
    }
    body->setProjectionExpressions(std::move(proj));
    auto groupBy = body->getGroupByExpressions();
    for (auto& expression : groupBy) rewriteExpressionTree(expression, rewriteRule);
    body->setGroupByExpressions(std::move(groupBy));
    auto orderBy = body->getOrderByExpressions();
    for (auto& expression : orderBy) rewriteExpressionTree(expression, rewriteRule);
    body->setOrderByExpressions(std::move(orderBy), body->getSortingOrders());
    auto aggregateExprs = body->getAggregateExpressions();
    expression_vector rewrittenAggregateExprs =
        replacementAggregateExpressions;
    rewrittenAggregateExprs.reserve(rewrittenAggregateExprs.size() +
                                     aggregateExprs.size());
    for (auto& aggregateExpr : aggregateExprs) {
      const auto eraseAggregate =
          aggregateExpr != nullptr &&
          (erasedAggregateUniqueNames.contains(aggregateExpr->getUniqueName()) ||
           erasedAggregateUniqueNames.contains(aggregateExpr->rawName()) ||
           erasedAggregateUniqueNames.contains(aggregateExpr->getParsedName()) ||
           (aggregateExpr->hasAlias() &&
            erasedAggregateUniqueNames.contains(aggregateExpr->getAlias())));
      if (eraseAggregate) {
        continue;
      }
      rewriteExpressionTree(aggregateExpr, rewriteRule);
      if (aggregateExpr != nullptr &&
          aggregateExpr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
        rewrittenAggregateExprs.push_back(std::move(aggregateExpr));
      }
    }
    body->setAggregateExpressions(std::move(rewrittenAggregateExprs));
  }
  for (auto& [anchorUniqueName, anchorNode, predicate] :
       nonzeroCountPreProjectionPredicates) {
    bool currentClauseBindsAnchor = false;
    auto* graphCollection = matchClause.getQueryGraphCollectionUnsafe();
    for (uint32_t graphIdx = 0;
         graphIdx < graphCollection->getNumQueryGraphs(); ++graphIdx) {
      if (graphCollection->getQueryGraph(graphIdx)->containsQueryNode(anchorUniqueName) ||
          graphCollection->getQueryGraph(graphIdx)->containsQueryRel(anchorUniqueName)) {
        currentClauseBindsAnchor = true;
        break;
      }
    }
    if (currentClauseBindsAnchor) {
      matchClause.setPredicate(
          binder->getExpressionBinder()->combineBooleanExpressions(
              ExpressionType::AND, matchClause.getPredicate(),
              std::move(predicate)));
      continue;
    }

    BoundMatchClause* earlierAnchorMatch = nullptr;
    for (uint32_t clauseIdx = 0;
         clauseIdx < queryPart.getNumReadingClause(); ++clauseIdx) {
      auto* clause = queryPart.getReadingClause(clauseIdx);
      if (clause == &matchClause) {
        break;
      }
      if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
        continue;
      }
      auto& earlierMatch = clause->cast<BoundMatchClause>();
      auto* earlierCollection = earlierMatch.getQueryGraphCollectionUnsafe();
      for (uint32_t graphIdx = 0;
           graphIdx < earlierCollection->getNumQueryGraphs(); ++graphIdx) {
        if (earlierCollection->getQueryGraph(graphIdx)->containsQueryNode(
                anchorUniqueName)) {
          earlierAnchorMatch = &earlierMatch;
          break;
        }
      }
      if (earlierAnchorMatch != nullptr) {
        break;
      }
    }
    if (earlierAnchorMatch != nullptr) {
      earlierAnchorMatch->setPredicate(
          binder->getExpressionBinder()->combineBooleanExpressions(
              ExpressionType::AND, earlierAnchorMatch->getPredicate(),
              std::move(predicate)));
      continue;
    }

    uint32_t queryPartIndex = UINT32_MAX;
    if (currentQuery_ != nullptr) {
      for (uint32_t i = 0; i < currentQuery_->getNumQueryParts(); ++i) {
        if (currentQuery_->getQueryPartUnsafe(i) == &queryPart) {
          queryPartIndex = i;
          break;
        }
      }
    }
    auto projectsAnchor = [&](NormalizedQueryPart& part) {
      if (!part.hasProjectionBody()) {
        return false;
      }
      const auto projections =
          part.getProjectionBody()->getProjectionExpressions();
      return std::any_of(
          projections.begin(), projections.end(), [&](const auto& expression) {
            return expression != nullptr &&
                   expression->getUniqueName() == anchorUniqueName;
          });
    };
    NormalizedQueryPart* filterPart = nullptr;
    if (projectsAnchor(queryPart)) {
      filterPart = &queryPart;
      projectionPredicateAnchorNodes.insert(anchorUniqueName);
    } else if (queryPartIndex != UINT32_MAX && queryPartIndex > 0) {
      auto* previousPart = currentQuery_->getQueryPartUnsafe(queryPartIndex - 1);
      if (previousPart->hasProjectionBody() &&
          (projectsAnchor(*previousPart) || anchorNode != nullptr)) {
        filterPart = previousPart;
      }
    }
    if (filterPart != nullptr) {
      if (!projectsAnchor(*filterPart) && anchorNode != nullptr &&
          filterPart->hasProjectionBody()) {
        auto* body = filterPart->getProjectionBodyUnsafe();
        auto projections = body->getProjectionExpressions();
        projections.push_back(anchorNode);
        body->setProjectionExpressions(std::move(projections));
        auto groupBy = body->getGroupByExpressions();
        const auto groupsByAnchor = std::any_of(
            groupBy.begin(), groupBy.end(), [&](const auto& expression) {
              return expression != nullptr &&
                     expression->getUniqueName() == anchorUniqueName;
            });
        if (!groupsByAnchor) {
          groupBy.push_back(anchorNode);
          body->setGroupByExpressions(std::move(groupBy));
        }
      }
      filterPart->setProjectionBodyPredicate(
          binder->getExpressionBinder()->combineBooleanExpressions(
              ExpressionType::AND,
              filterPart->getProjectionBodyPredicate(),
              std::move(predicate)));
    } else {
      queryPart.setProjectionBodyPredicate(
          binder->getExpressionBinder()->combineBooleanExpressions(
              ExpressionType::AND, queryPart.getProjectionBodyPredicate(),
              std::move(predicate)));
    }
  }
}

void RewriterV4::rewriteReferencesFromPreviousQueryPart(
    NormalizedQueryPart& queryPart) {
  if ((uniqueNameRewriteMap.empty() && deferredPropertyRewriteMap.empty()) ||
      !queryPart.hasProjectionBody()) {
    return;
  }

  auto* body = queryPart.getProjectionBodyUnsafe();
  auto aggregateExprs = body->getAggregateExpressions();
  std::unordered_set<std::string> erasedAggregates;

  const ExpressionRewriteRule rewriteRule =
      [&](std::shared_ptr<Expression>& expr) -> bool {
    if (!expr) {
      return true;
    }

    if (expr->expressionType == ExpressionType::PROPERTY) {
      auto* property = expr->ptrCast<PropertyExpression>();
      auto pos = deferredPropertyRewriteMap.find(deferredPropertyKey(
          property->getVariableName(), property->getPropertyName()));
      if (pos == deferredPropertyRewriteMap.end()) {
        pos = deferredPropertyRewriteMap.find(deferredPropertyKey(
            property->getRawVariableName(), property->getPropertyName()));
      }
      if (pos != deferredPropertyRewriteMap.end()) {
        expr = deepCopyShared(pos->second);
        return true;
      }
    }

    if (auto pos = uniqueNameRewriteMap.find(expr->getUniqueName());
        pos != uniqueNameRewriteMap.end()) {
      const auto replacedUniqueName = expr->getUniqueName();
      for (auto& aggregateExpr : aggregateExprs) {
        // A partition input and its enclosing rollup can share a name suffix.
        if (aggregateExpr->getUniqueName() == replacedUniqueName) {
          erasedAggregates.insert(aggregateExpr->getUniqueName());
        }
      }
      expr = deepCopyShared(pos->second);
      return true;
    }

    return false;
  };

  auto projections = body->getProjectionExpressions();
  for (auto& projection : projections) {
    rewriteExpressionTree(projection, rewriteRule);
  }
  auto groupByExpressions = body->getGroupByExpressions();
  for (auto& groupBy : groupByExpressions) {
    rewriteExpressionTree(groupBy, rewriteRule);
  }
  if (queryPart.hasProjectionBodyPredicate()) {
    auto predicate = queryPart.getProjectionBodyPredicate();
    rewriteExpressionTree(predicate, rewriteRule);
    queryPart.setProjectionBodyPredicate(std::move(predicate));
  }
  for (auto& aggregateExpr : aggregateExprs) {
    rewriteExpressionTree(aggregateExpr, rewriteRule);
  }

  expression_vector newAggregateExprs;
  for (auto& aggregateExpr : aggregateExprs) {
    if (!erasedAggregates.contains(aggregateExpr->getUniqueName())) {
      newAggregateExprs.push_back(std::move(aggregateExpr));
    }
  }
  body->setProjectionExpressions(std::move(projections));
  body->setGroupByExpressions(std::move(groupByExpressions));
  body->setAggregateExpressions(std::move(newAggregateExprs));
  deferredPropertyRewriteMap.clear();
}

void RewriterV4::rewritePatternGraph(NormalizedQueryPart& queryPart,
                                     BoundMatchClause& matchClause,
                                     PatternIR& nodesIR,
                                     IndexRewriteCandidate& candidate) {
  if (candidate.weightedRecursiveRelCoverageOnly) {
    return;
  }
  // The candidate was rematched against nodesIR, so all positions are local to
  // the current QueryGraph. Copy them into the catalog IR used by the existing
  // graph rewrite routines.
  auto& storedIR = candidate.info->getPatternIR();
  for (size_t i = 0; i < storedIR.nodesInfo.size() && i < candidate.indexIR.nodesInfo.size(); ++i) {
    storedIR.nodesInfo[i].matchedIdx = candidate.indexIR.nodesInfo[i].matchedIdx;
  }
  for (size_t i = 0; i < storedIR.relsInfo.size() && i < candidate.indexIR.relsInfo.size(); ++i) {
    storedIR.relsInfo[i].matchedIdx = candidate.indexIR.relsInfo[i].matchedIdx;
  }
  switch (candidate.info->fillType) {
    case FillEntryType::NODE:
      nodeIndexRewrite(queryPart, matchClause, nodesIR, *candidate.entry,
                       *candidate.queryGraph);
      break;
    case FillEntryType::REL:
      relIndexRewrite(queryPart, matchClause, nodesIR, *candidate.entry);
      break;
    case FillEntryType::VARIADIC_REL:
      variadicRelIndexRewrite(queryPart, matchClause, nodesIR,
                              *candidate.entry);
      break;
    default:
      THROW_INDEX_EXCEPTION(
          "Unsupported fill type for rewrite: " +
          std::to_string(static_cast<int>(candidate.info->fillType)));
  }
}

void RewriterV4::dropProjectionsForRemovedPatterns(
    NormalizedQueryPart& queryPart,
    const std::unordered_set<std::string>& removedNodeUniqueNames) {
  if (removedNodeUniqueNames.empty() || !queryPart.hasProjectionBody()) {
    return;
  }
  auto* body = queryPart.getProjectionBodyUnsafe();
  auto projExprs = body->getProjectionExpressions();
  expression_vector filtered;
  filtered.reserve(projExprs.size());
  for (auto& expr : projExprs) {
    if (expr != nullptr && ExpressionUtil::isNodePattern(*expr)) {
      auto* node = expr->ptrCast<NodeExpression>();
      if (node != nullptr &&
          removedNodeUniqueNames.contains(node->getUniqueName()) &&
          !projectionPredicateAnchorNodes.contains(node->getUniqueName())) {
        continue;
      }
    }
    filtered.push_back(expr);
  }
  body->setProjectionExpressions(std::move(filtered));
}

void RewriterV4::recordDeferredPredicatesFromMatch(
    const BoundMatchClause& matchClause,
    const std::unordered_map<std::string, std::string>& uniqueToRawVar,
    const std::unordered_set<std::string>& removedNodeUniqueNames,
    const std::unordered_set<std::string>& projectedPatternUniqueNames) {
  if (removedNodeUniqueNames.empty() || !matchClause.hasPredicate()) {
    return;
  }
  auto conjuncts = matchClause.getConjunctivePredicates();
  if (conjuncts.empty()) {
    return;
  }
  for (const auto& removedUnique : removedNodeUniqueNames) {
    if (!projectedPatternUniqueNames.contains(removedUnique)) {
      continue;
    }
    auto itRaw = uniqueToRawVar.find(removedUnique);
    if (itRaw == uniqueToRawVar.end()) {
      continue;
    }
    DeferredRebindPredicate deferred;
    deferred.oldUniqueName = removedUnique;
    deferred.rawVarName = itRaw->second;
    for (auto& conj : conjuncts) {
      if (conj == nullptr) {
        continue;
      }
      auto referencedVars = collectPropertyVarUniqueNames(conj);
      if (referencedVars.size() == 1 && referencedVars.contains(removedUnique)) {
        deferred.conjuncts.push_back(deepCopyShared(conj));
      }
    }
    if (!deferred.conjuncts.empty()) {
      deferredRebindPredicates.push_back(std::move(deferred));
    }
  }
}

void RewriterV4::applyDeferredRebindPredicates(NormalizedQueryPart& queryPart) {
  if (deferredRebindPredicates.empty()) {
    return;
  }
  if (binder == nullptr) {
    deferredRebindPredicates.clear();
    return;
  }
  auto* exprBinder = binder->getExpressionBinder();
  if (exprBinder == nullptr) {
    deferredRebindPredicates.clear();
    return;
  }

  std::vector<DeferredRebindPredicate> remaining;
  remaining.reserve(deferredRebindPredicates.size());

  for (auto& deferred : deferredRebindPredicates) {
    bool applied = false;
    for (auto i = 0u; i < queryPart.getNumReadingClause() && !applied; ++i) {
      auto* clause = queryPart.getReadingClause(i);
      if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
        continue;
      }
      auto& matchClause = clause->cast<BoundMatchClause>();
      auto* collection = matchClause.getQueryGraphCollectionUnsafe();
      if (collection == nullptr || collection->getNumQueryGraphs() == 0) {
        continue;
      }
      auto* qg = collection->getQueryGraphUnsafe(0);
      if (qg == nullptr || !qg->queryNodeNameToPosMap.contains(deferred.oldUniqueName)) {
        continue;
      }
      auto predicate = matchClause.hasPredicate() ? matchClause.getPredicate() : nullptr;
      for (auto& conj : deferred.conjuncts) {
        if (conj == nullptr) {
          continue;
        }
        predicate = exprBinder->combineBooleanExpressions(ExpressionType::AND,
                                                          conj, predicate);
      }
      matchClause.setPredicate(std::move(predicate));
      applied = true;
    }

    if (!applied) {
      remaining.push_back(std::move(deferred));
    }
  }

  deferredRebindPredicates = std::move(remaining);
}

}  // namespace binder
}  // namespace neug
