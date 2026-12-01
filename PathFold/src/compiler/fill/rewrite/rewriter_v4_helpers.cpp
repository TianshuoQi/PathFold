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
#include "neug/compiler/binder/rewriter/rewrite_order.h"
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
#include "rewriter_v4_internal.h"

using namespace neug::common;
using namespace neug::catalog;
namespace neug {
namespace binder {
using namespace rewriter_v4_detail;

namespace rewriter_v4_detail {

std::string tableLabel(const catalog::TableCatalogEntry* entry,
                                     const RelLabelMap& labels) {
  const auto found = labels.find(entry->getTableID());
  return found == labels.end() ? entry->getName() : found->second;
}

std::shared_ptr<Expression> deepCopyShared(const std::shared_ptr<Expression>& expr) {
  if (expr == nullptr) {
    return nullptr;
  }
  auto copied = expr->copy();
  return std::shared_ptr<Expression>(copied.release());
}

std::string deferredPropertyKey(const std::string& variableName,
                                       const std::string& propertyName) {
  return variableName + '\x1f' + propertyName;
}

std::string canonicalizePredicateForMatchedIndex(
    const Expression& predicate, const PatternIR& queryIR,
    const PatternIR& indexIR) {
  try {
    if (auto exists = extractFillExistsPredicate(predicate, queryIR)) {
      const auto mapNode = [&](uint64_t queryPos) -> uint64_t {
        for (size_t i = 0; i < indexIR.nodesInfo.size(); ++i) {
          if (indexIR.nodesInfo[i].matchedIdx == queryPos) return i;
        }
        return UINT64_MAX;
      };
      exists->srcNodePos = mapNode(exists->srcNodePos);
      exists->dstNodePos = mapNode(exists->dstNodePos);
      if (exists->srcNodePos == UINT64_MAX || exists->dstNodePos == UINT64_MAX)
        return "@unmatched-graph-predicate";
      return fillExistsPredicateKey(std::move(*exists));
    }
  } catch (const std::exception&) {
    // Unsupported query predicates must decline a substitution, not make an
    // otherwise valid original query fail to bind.
    return "@unmatched-graph-predicate";
  }
  IndexPredicateBindings bindings;
  for (size_t i = 0; i < indexIR.nodesInfo.size(); ++i) {
    const auto queryPos = indexIR.nodesInfo[i].matchedIdx;
    if (queryPos < queryIR.nodesInfo.size()) {
      bindings.emplace(queryIR.nodesInfo[queryPos].uniqName,
                       "node:" + std::to_string(i));
    }
  }
  for (size_t i = 0; i < indexIR.relsInfo.size(); ++i) {
    const auto queryPos = indexIR.relsInfo[i].matchedIdx;
    if (queryPos < queryIR.relsInfo.size()) {
      bindings.emplace(queryIR.relsInfo[queryPos].uniqName,
                       "rel:" + std::to_string(i));
    }
  }
  return makeIndexPredicateKey(predicate, bindings)
      .value_or("@unmatched-typed-predicate");
}

bool predicateCoveredByFill(
    const Expression& predicate, const PatternIR& queryIR,
    const PatternIR& indexIR,
    const std::vector<std::string>& coveredPredicateTemplates) {
  const auto canonical =
      canonicalizePredicateForMatchedIndex(predicate, queryIR, indexIR);
  if (std::find(coveredPredicateTemplates.begin(), coveredPredicateTemplates.end(), canonical) !=
      coveredPredicateTemplates.end()) return true;
  auto signature = fillPredicateSignature(predicate, queryIR, true,
      main::MetadataRegistry::getCatalog(), &neug::Constants::DEFAULT_TRANSACTION);
  return signature && std::find(coveredPredicateTemplates.begin(),
      coveredPredicateTemplates.end(), *signature) != coveredPredicateTemplates.end();
}

// These persisted values describe a complete group, not additive partial
// statistics. In particular the old SUM lowering cannot consume AVG, DISTINCT,
// extrema or floating SUM after removing only a local portion of a query.
// A public COUNT(graph identity) is also a row count when its complete
// source consists of mandatory MATCH clauses. Bind the source to prove that
// the counted identity is present, rather than interpreting COUNT text.
bool provesPublicIdentityRowCount(const FillIndexAuxInfo& info,
                                        size_t column, main::ClientContext* context,
                                        bool allowSingleStageCompatibility) {
  if ((info.usesWorkloadCompatibility() && !allowSingleStageCompatibility) || info.getSourceQuery().empty() ||
      info.getFillType() != FillEntryType::NODE || column >= info.getTargetColumns().size()) return false;
  const auto& target = info.getTargetColumns()[column];
  if (target.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
      target.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) return false;
  // The bound-source proof below can only establish a public COUNT of a
  // graph identity. An explicitly different aggregate cannot qualify, so
  // reject it before parsing and binding the source again.
  if (column < info.getIndexColumnInfos().size()) {
    const auto& metadata = info.getIndexColumnInfos()[column];
    // A projected property column is never the COUNT aggregate required
    // below. Only proven sources are cached, so without this check every
    // validated aggregate re-parses and re-binds such a source.
    if (metadata && (metadata->columnType == IndexColumnType::NODE_PROPERTY ||
                     metadata->columnType == IndexColumnType::REL_PROPERTY))
      return false;
    if (metadata && metadata->columnType == IndexColumnType::NODE_AGGREGATE) {
      auto function = static_cast<const NodeAggregationIndexColnumInfo&>(*metadata)
                          .aggregateFuncName;
      std::transform(function.begin(), function.end(), function.begin(),
                     [](unsigned char ch) { return std::toupper(ch); });
      if (!function.empty() && function != "COUNT" && function != "COUNT_STAR")
        return false;
    }
  }
  // This proof depends on the persisted source and current catalog, not the
  // consumer query. Keep column and compatibility mode in the key and cache
  // only success; source bindings remain fresh after any visible DDL.
  static thread_local std::unordered_map<std::string, std::string> provenSources;
  const auto& sourceText = info.getSourceQuery();
  const auto proofKey = std::to_string(sourceText.size()) + ":" + sourceText +
      ":" + info.getTableName() + ":" + std::to_string(column) +
      ":" + (allowSingleStageCompatibility ? "1" : "0");
  const auto schema = snapshotFillSourceSchema(*context);
  const auto proof = provenSources.find(proofKey);
  if (!context->useInternalCatalogEntry() && proof != provenSources.end() &&
      proof->second == schema) return true;
  try {
    const auto parsed = parser::Parser::parseQuery(sourceText);
    if (parsed.size() != 1) return false;
    Binder sourceBinder(context); sourceBinder.setAllowIndexRewrite(false);
    const auto bound = sourceBinder.bind(*parsed[0]);
    if (bound->getStatementType() != StatementType::QUERY) return false;
    const auto& regular = bound->constCast<BoundRegularQuery>();
    if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery() || regular.getNumSingleQueries() != 1) return false;
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() != 1) return false;
    const auto* part = query->getQueryPart(0);
    if (part->hasUpdatingClause() || !part->hasProjectionBody() || part->hasProjectionBodyPredicate() || part->getNumReadingClause() != 1) return false;
    const auto* clause = part->getReadingClause(0);
    if (clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& match = clause->constCast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint()) return false;
    const auto* body = part->getProjectionBody();
    const auto values = body->getProjectionExpressions();
    const auto groups = body->getGroupByExpressions();
    if (body->isDistinct() || body->hasSkipOrLimit() || body->hasOrderByExpressions() ||
        column + 1 >= values.size() || groups.size() != 1 || values[0]->expressionType != ExpressionType::PROPERTY ||
        groups[0]->getUniqueName() != values[0]->getUniqueName()) return false;
    auto* table = resolveFillTargetTable(info, *context);
    if (!table || !values[0]->constCast<PropertyExpression>().isPrimaryKey(table->getTableID())) return false;
    const auto& expression = values[column + 1];
    if (expression->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
    const auto& aggregate = expression->constCast<AggregateFunctionExpression>();
    if (aggregate.isDistinct() || aggregate.getFunction().name != "COUNT" || aggregate.getNumChildren() != 1 ||
        aggregate.getChild(0)->expressionType != ExpressionType::PATTERN) return false;
    const auto* gc = match.getQueryGraphCollection();
    for (const auto& rel : gc->getQueryRels()) if (rel->isRecursive()) return false;
    for (uint32_t i = 0; i < gc->getNumQueryGraphs(); ++i) {
      const auto* graph = gc->getQueryGraph(i);
      const auto& identity = aggregate.getChild(0)->getUniqueName();
      if (graph->containsQueryNode(identity) || graph->containsQueryRel(identity)) {
        if (!context->useInternalCatalogEntry()) {
          if (provenSources.size() >= 64) provenSources.clear();
          provenSources[proofKey] = schema;
        }
        return true;
      }
    }
  } catch (const std::exception&) { return false; }
  return false;
}

bool hasOnlyPublicNodeProjections(const FillIndexAuxInfo& indexInfo) {
  bool projectionOnly = indexInfo.getFillType() == FillEntryType::NODE;
  bool hasPublicProjection = false;
  for (size_t i = 0; i < indexInfo.getTargetColumns().size(); ++i) {
    const auto& name = indexInfo.getTargetColumns()[i];
    if (name.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) ||
        name.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) continue;
    hasPublicProjection = true;
    projectionOnly &= i < indexInfo.getIndexColumnInfos().size() &&
        indexInfo.getIndexColumnInfos()[i] != nullptr &&
        indexInfo.getIndexColumnInfos()[i]->columnType == IndexColumnType::NODE_PROPERTY;
  }
  return projectionOnly && hasPublicProjection;
}

// Only a public row count describes the number of source rows removed by a
// local replacement. A nullable COUNT(expr), DISTINCT count, SUM, or private
// maintenance count is not interchangeable with COUNT(*).
bool isPublicRowCount(const FillIndexAuxInfo& info, size_t column) {
  if ((info.getFillType() != FillEntryType::NODE && info.getFillType() != FillEntryType::REL) ||
      column >= info.getIndexColumnInfos().size() ||
      column >= info.getTargetColumns().size()) return false;
  const auto& target = info.getTargetColumns()[column];
  if (target.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
      target.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) return false;
  const auto& metadata = info.getIndexColumnInfos()[column];
  if (metadata == nullptr) return false;
  std::string spelling, function;
  if (info.getFillType() == FillEntryType::NODE && metadata->columnType == IndexColumnType::NODE_AGGREGATE) {
    const auto& aggregate = static_cast<const NodeAggregationIndexColnumInfo&>(*metadata);
    spelling = aggregate.nameTemplate;
    function = aggregate.aggregateFuncName;
  } else if (info.getFillType() == FillEntryType::REL && metadata->columnType == IndexColumnType::REL_AGGREGATE) {
    const auto& aggregate = static_cast<const RelIndexColnumInfo&>(*metadata);
    spelling = aggregate.nameTemplate;
    function = aggregate.aggregateFuncName;
  } else {
    return false;
  }
  std::erase_if(spelling, [](unsigned char ch) { return std::isspace(ch); });
  std::transform(spelling.begin(), spelling.end(), spelling.begin(),
                 [](unsigned char ch) { return std::toupper(ch); });
  std::transform(function.begin(), function.end(), function.begin(),
                 [](unsigned char ch) { return std::toupper(ch); });
  return spelling == "COUNT(*)" && (function == "COUNT" || function == "COUNT_STAR");
}

bool sameCountProperty(const std::shared_ptr<Expression>& left,
                              const std::shared_ptr<Expression>& right) {
  if (!left || !right || left->expressionType != ExpressionType::PROPERTY ||
      right->expressionType != ExpressionType::PROPERTY) return false;
  const auto& a = left->constCast<PropertyExpression>();
  const auto& b = right->constCast<PropertyExpression>();
  return a.getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
      b.getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
      a.isSingleLabel() && b.isSingleLabel() &&
      a.getSingleTableID() == b.getSingleTableID() &&
      a.getVariableName() == b.getVariableName() &&
      a.getPropertyName() == b.getPropertyName();
}

bool matchesCountProduct(const std::shared_ptr<Expression>& expression,
                               const expression_vector& factors) {
  expression_vector leaves;
  std::function<bool(const std::shared_ptr<Expression>&)> collect = [&](const auto& e) {
    if (!e) return false;
    if (e->expressionType == ExpressionType::PROPERTY) {
      leaves.push_back(e);
      return true;
    }
    return e->expressionType == ExpressionType::FUNCTION && e->getNumChildren() == 2 &&
        e->template constCast<ScalarFunctionExpression>().getFunction().name == "*" &&
        collect(e->getChild(0)) && collect(e->getChild(1));
  };
  if (!collect(expression) || leaves.size() != factors.size()) return false;
  for (size_t i = 0; i < leaves.size(); ++i)
    if (!sameCountProperty(leaves[i], factors[i])) return false;
  return true;
}

std::shared_ptr<PropertyExpression> makeFillPropertyExpressionImpl(
    catalog::TableCatalogEntry* fillTableEntry, table_id_t fillTableId,
    const std::string& varUniqueName, const std::string& rawVariableName,
    const std::string& propertyName) {
  auto propType = fillTableEntry->getProperty(propertyName).getType().copy();
  table_id_map_t<SingleLabelPropertyInfo> infos;
  infos.insert({fillTableId,
                SingleLabelPropertyInfo(true /* exists */,
                                        false /* isPrimaryKey */)});
  return std::make_shared<PropertyExpression>(
      std::move(propType), propertyName, varUniqueName, rawVariableName,
      std::move(infos));
}

std::shared_ptr<VariableExpression> makeProjectionAliasReference(
    const Expression& projectedExpr, const std::string& alias) {
  auto aliasRef = std::make_shared<VariableExpression>(
      projectedExpr.getDataType().copy(), projectedExpr.getUniqueName(), alias);
  aliasRef->setAlias(alias);
  return aliasRef;
}

std::shared_ptr<AggregateFunctionExpression> makeValueAggregateExpression(
    main::ClientContext* clientContext, std::shared_ptr<Expression> child,
    const std::string& alias, const std::string& parsedName,
    std::vector<std::string> rawNameVariables,
    const std::string& functionName, bool isDistinct) {
  expression_vector children;
  children.push_back(std::move(child));
  std::vector<LogicalType> childTypes;
  childTypes.push_back(children[0]->getDataType().copy());
  auto* functionEntry = clientContext->getCatalog()->getFunctionEntry(
      clientContext->getTransaction(), functionName);
  auto function =
      function::BuiltInFunctionsUtils::matchAggregateFunction(
          functionName, childTypes, isDistinct,
          functionEntry->ptrCast<catalog::FunctionCatalogEntry>())
          ->copy();
  std::unique_ptr<function::FunctionBindData> bindData;
  if (function.bindFunc) {
    auto bindInput = function::ScalarBindFuncInput{
        children, &function, clientContext,
        std::vector<std::string>{} /* optionalArguments */};
    bindData = function.bindFunc(bindInput);
  } else {
    bindData =
        std::make_unique<function::FunctionBindData>(
            LogicalType(function.returnTypeID));
  }
  auto uniqueName = AggregateFunctionExpression::getUniqueName(
      function.name, children, function.isDistinct);
  auto aggregate = std::make_shared<AggregateFunctionExpression>(
      std::move(function), std::move(bindData), std::move(children),
      std::move(uniqueName));
  aggregate->setParsedName(parsedName);
  aggregate->setRawNameVariables(std::move(rawNameVariables));
  if (!alias.empty()) {
    aggregate->setAlias(alias);
  }
  return aggregate;
}

std::shared_ptr<Expression> makeZeroIfNullExpression(
    Binder* binder, std::shared_ptr<Expression> expr) {
  if (binder == nullptr || expr == nullptr) {
    return expr;
  }
  auto zero = Value::createDefaultValue(expr->getDataType());
  auto zeroExpr =
      std::make_shared<LiteralExpression>(zero, zero.toString());
  expression_vector isNullChildren;
  isNullChildren.push_back(deepCopyShared(expr));
  auto isNull = binder->getExpressionBinder()->bindNullOperatorExpression(
      ExpressionType::IS_NULL, isNullChildren);
  const auto uniqueName = "idx_coalesce_zero(" + expr->getUniqueName() + ")";
  auto result = std::make_shared<CaseExpression>(
      expr->getDataType().copy(), std::move(expr), uniqueName);
  result->addCaseAlternative(std::move(isNull), std::move(zeroExpr));
  return result;
}

// A FILL value belongs to a single node table. When the rewritten pattern is
// a simple path, planning it from the fill node outward lets the presence
// conjunct prune the first scan; on the stock join order the same conjunct is
// evaluated only after the final expansion has already multiplied the rows.
std::shared_ptr<BoundJoinHintNode> makeFillAnchorJoinHint(
    const QueryGraphCollection& collection,
    const std::shared_ptr<NodeExpression>& anchor) {
  if (anchor == nullptr || collection.getNumQueryGraphs() != 1) {
    return nullptr;
  }
  const auto graph = collection.getQueryGraph(0);
  const auto nodes = graph->getQueryNodes();
  const auto rels = graph->getQueryRels();
  if (nodes.size() < 2 || rels.size() + 1 != nodes.size()) {
    return nullptr;
  }
  bool bindsAnchor = false;
  for (const auto& node : nodes) {
    bindsAnchor |= node->getUniqueName() == anchor->getUniqueName();
  }
  if (!bindsAnchor) {
    return nullptr;
  }
  std::set<std::pair<std::string, std::string>> endpointPairs;
  std::unordered_map<std::string, uint32_t> degree;
  for (const auto& rel : rels) {
    if (rel == nullptr || rel->isRecursive()) {
      return nullptr;
    }
    const auto& src = rel->getSrcNode()->getUniqueName();
    const auto& dst = rel->getDstNode()->getUniqueName();
    if (src == dst ||
        !endpointPairs.emplace(std::min(src, dst), std::max(src, dst)).second) {
      return nullptr;
    }
    ++degree[src];
    ++degree[dst];
  }
  for (const auto& [name, incident] : degree) {
    if (incident > 2) {
      return nullptr;
    }
  }
  auto hint = std::make_shared<BoundJoinHintNode>(anchor);
  auto current = anchor;
  std::unordered_set<std::string> visited;
  while (true) {
    std::shared_ptr<RelExpression> next;
    for (const auto& rel : rels) {
      if (visited.contains(rel->getUniqueName())) {
        continue;
      }
      if (rel->getSrcNode()->getUniqueName() == current->getUniqueName() ||
          rel->getDstNode()->getUniqueName() == current->getUniqueName()) {
        next = rel;
        break;
      }
    }
    if (next == nullptr) {
      break;
    }
    visited.insert(next->getUniqueName());
    auto edgeHint = std::make_shared<BoundJoinHintNode>(next);
    edgeHint->expandE = true;
    edgeHint->addChild(hint);
    auto nextNode = next->getSrcNode()->getUniqueName() ==
                            current->getUniqueName()
                        ? next->getDstNode()
                        : next->getSrcNode();
    hint = std::make_shared<BoundJoinHintNode>(nextNode);
    hint->getV = true;
    hint->addChild(edgeHint);
    current = nextNode;
  }
  if (visited.size() != rels.size()) {
    return nullptr;
  }
  return hint;
}

bool endsWith(const std::string& value, const std::string& suffix) {
  return value.size() >= suffix.size() &&
         value.compare(value.size() - suffix.size(), suffix.size(), suffix) == 0;
}

std::optional<std::pair<std::string, std::string>>
directionAwareCounterpartColumns(const catalog::TableCatalogEntry& tableEntry,
                                 const std::string& propertyName) {
  constexpr std::string_view fwdSuffix{"_fwd"};
  constexpr std::string_view revSuffix{"_rev"};
  if (endsWith(propertyName, std::string(fwdSuffix))) {
    auto base = propertyName.substr(0, propertyName.size() - fwdSuffix.size());
    auto reverse = base + std::string(revSuffix);
    if (tableEntry.containsProperty(reverse)) {
      return std::make_pair(propertyName, reverse);
    }
  }
  if (endsWith(propertyName, std::string(revSuffix))) {
    auto base = propertyName.substr(0, propertyName.size() - revSuffix.size());
    auto forward = base + std::string(fwdSuffix);
    if (tableEntry.containsProperty(forward)) {
      return std::make_pair(forward, propertyName);
    }
  }
  return std::nullopt;
}

std::shared_ptr<Expression> makeDirectionAwareRelPropertyExpression(
    Binder* binder, catalog::TableCatalogEntry* fillTableEntry,
    table_id_t fillTableID, const std::string& varUniqueName,
    const std::string& rawVariableName, const std::string& propertyName,
    const std::string& forwardPropertyName,
    const std::string& reversePropertyName, bool directionAwareSameLabelRel,
    const std::shared_ptr<RelExpression>& targetRel,
    const std::string& directionReferenceNodeUniqueName,
    const std::string& directionReferenceNodeRawName) {
  if (binder == nullptr || targetRel == nullptr ||
      !directionAwareSameLabelRel || forwardPropertyName.empty() ||
      reversePropertyName.empty()) {
    return makeFillPropertyExpressionImpl(fillTableEntry, fillTableID,
                                          varUniqueName, rawVariableName,
                                          propertyName);
  }

  auto forward = makeFillPropertyExpressionImpl(
      fillTableEntry, fillTableID, varUniqueName, rawVariableName,
      forwardPropertyName);
  auto reverse = makeFillPropertyExpressionImpl(
      fillTableEntry, fillTableID, varUniqueName, rawVariableName,
      reversePropertyName);

  expression_vector startNodeArgs;
  startNodeArgs.push_back(targetRel);
  startNodeArgs.push_back(
      binder->getExpressionBinder()->createLiteralExpression(
          InternalKeyword::SRC));
  auto startNode = binder->getExpressionBinder()->bindScalarFunctionExpression(
      startNodeArgs, function::StructExtractFunctions::name);
  auto referenceNode = targetRel->getSrcNode();
  const auto matchesDirectionReference =
      [&](const std::shared_ptr<NodeExpression>& node) {
        return node != nullptr &&
               ((!directionReferenceNodeUniqueName.empty() &&
                 node->getUniqueName() ==
                     directionReferenceNodeUniqueName) ||
                (!directionReferenceNodeRawName.empty() &&
                 node->getVariableName() == directionReferenceNodeRawName));
      };
  if (!matchesDirectionReference(referenceNode) &&
      matchesDirectionReference(targetRel->getDstNode())) {
    referenceNode = targetRel->getDstNode();
  }
  auto isForward =
      binder->getExpressionBinder()->createEqualityComparisonExpression(
          std::move(startNode), referenceNode);
  const auto uniqueName = "idx_direction_aware_rel_property(" +
                          forward->getUniqueName() + "," +
                          reverse->getUniqueName() + "," +
                          referenceNode->getUniqueName() + ")";
  auto result = std::make_shared<CaseExpression>(
      forward->getDataType().copy(), std::move(reverse),
      uniqueName);
  result->addCaseAlternative(std::move(isForward), std::move(forward));
  return result;
}

void rewriteExpressionTree(std::shared_ptr<Expression>& expr,
                                  const ExpressionRewriteRule& rule) {
  if (expr == nullptr) {
    return;
  }
  if (rule(expr) || expr == nullptr) {
    return;
  }

  if (expr->expressionType == ExpressionType::CASE_ELSE) {
    auto* caseExpr = expr->ptrCast<CaseExpression>();
    if (caseExpr != nullptr) {
      for (auto i = 0u; i < caseExpr->getNumCaseAlternatives(); ++i) {
        auto* alt = caseExpr->getCaseAlternative(i);
        if (alt == nullptr) {
          continue;
        }
        rewriteExpressionTree(alt->whenExpression, rule);
        rewriteExpressionTree(alt->thenExpression, rule);
      }
      auto elseExpr = caseExpr->getElseExpression();
      rewriteExpressionTree(elseExpr, rule);
      caseExpr->setElseExpression(std::move(elseExpr));
    }
    return;
  }

  for (auto i = 0u; i < expr->getNumChildren(); ++i) {
    auto child = expr->getChild(i);
    rewriteExpressionTree(child, rule);
    expr->setChild(i, std::move(child));
  }
}

std::unordered_set<std::string> collectDependentVarNames(
    const std::shared_ptr<Expression>& expr) {
  std::unordered_set<std::string> vars;
  if (expr == nullptr) {
    return vars;
  }
  DependentVarNameCollector collector;
  collector.visit(expr);
  return collector.getVarNames();
}

void collectAggregateUniqueNames(const std::shared_ptr<Expression>& expr,
                                        std::unordered_set<std::string>& out) {
  if (expr == nullptr) {
    return;
  }
  if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    out.insert(expr->getUniqueName());
    out.insert(expr->rawName());
  }
  for (auto& child : ExpressionChildrenCollector::collectChildren(*expr)) {
    collectAggregateUniqueNames(child, out);
  }
}

bool isInternalPatternProperty(const PropertyExpression& propExpr) {
  const auto& propertyName = propExpr.getPropertyName();
  return propertyName == common::InternalKeyword::ID ||
         propertyName == common::InternalKeyword::LABEL ||
         propertyName == common::InternalKeyword::SRC ||
         propertyName == common::InternalKeyword::DST ||
         propertyName == common::InternalKeyword::DIRECTION;
}

bool referencesRemovedPatternVariables(
    const std::shared_ptr<Expression>& expr, PatternIR& nodesIR,
    uint64_t anchorQueryNodeIdx,
    const std::unordered_set<std::string>* retainedNodeUniqueNames,
    const std::unordered_set<std::string>* retainedRelUniqueNames) {
  if (expr == nullptr) {
    return false;
  }
  DependentVarNameCollector collector;
  collector.visit(expr);
  const auto varNames = collector.getVarNames();
  for (size_t i = 0; i < nodesIR.nodesInfo.size(); ++i) {
    const auto& nodeInfo = nodesIR.nodesInfo[i];
    if (i == anchorQueryNodeIdx || nodeInfo.matchedIdx == UINT64_MAX) {
      continue;
    }
    if (retainedNodeUniqueNames != nullptr &&
        retainedNodeUniqueNames->contains(nodeInfo.uniqName)) {
      continue;
    }
    if (varNames.contains(nodeInfo.uniqName) ||
        varNames.contains(nodeInfo.varName)) {
      return true;
    }
  }
  for (const auto& [relUniqueName, relPos] : nodesIR.relUniqueNameToPos) {
    if (relPos >= nodesIR.relsInfo.size()) return true;
    if (nodesIR.relsInfo[relPos].matchedIdx == UINT64_MAX) continue;
    if (retainedRelUniqueNames != nullptr &&
        retainedRelUniqueNames->contains(relUniqueName)) {
      continue;
    }
    if (varNames.contains(relUniqueName)) {
      return true;
    }
  }
  return false;
}

void addRelAndEndpoints(QueryGraph& graph,
                               const std::shared_ptr<RelExpression>& rel) {
  if (rel == nullptr) {
    return;
  }
  graph.addQueryNode(rel->getSrcNode());
  graph.addQueryNode(rel->getDstNode());
  graph.addQueryRel(rel);
}

bool nodeHasTableID(const std::shared_ptr<NodeExpression>& node,
                           uint32_t tableID) {
  if (node == nullptr || tableID == UINT32_MAX) {
    return false;
  }
  const auto& tableIDs = node->getTableIDs();
  return std::find(tableIDs.begin(), tableIDs.end(), tableID) !=
         tableIDs.end();
}

std::vector<std::shared_ptr<NodeExpression>>
collectMatchedFillEndpointNodes(
    const QueryGraph& patternGraph, const catalog::FillIndexAuxInfo& indexInfo,
    const std::vector<NodeInfo>& indexNodesInfo) {
  std::vector<std::shared_ptr<NodeExpression>> candidates;
  std::shared_ptr<NodeExpression> explicitSrc;
  std::shared_ptr<NodeExpression> explicitDst;
  for (const auto& nodeInfo : indexNodesInfo) {
    if (nodeInfo.matchedIdx == UINT64_MAX ||
        nodeInfo.matchedIdx >= patternGraph.getNumQueryNodes()) {
      continue;
    }
    auto node = patternGraph.getQueryNode(nodeInfo.matchedIdx);
    if (!indexInfo.getSrcNodeUniqueName().empty() &&
        nodeInfo.uniqName == indexInfo.getSrcNodeUniqueName()) {
      explicitSrc = node;
    }
    if (!indexInfo.getDstNodeUniqueName().empty() &&
        nodeInfo.uniqName == indexInfo.getDstNodeUniqueName()) {
      explicitDst = node;
    }
    if (nodeHasTableID(node, indexInfo.getSrcTableId()) ||
        nodeHasTableID(node, indexInfo.getDstTableId())) {
      candidates.push_back(node);
    }
  }

  if (explicitSrc != nullptr && explicitDst != nullptr) {
    return {explicitSrc, explicitDst};
  }

  if (indexInfo.getSrcTableId() == indexInfo.getDstTableId()) {
    if (candidates.size() == 2) {
      return candidates;
    }
    return {};
  }

  std::shared_ptr<NodeExpression> srcNode;
  std::shared_ptr<NodeExpression> dstNode;
  for (auto& node : candidates) {
    if (srcNode == nullptr && nodeHasTableID(node, indexInfo.getSrcTableId())) {
      srcNode = node;
    }
    if (dstNode == nullptr && nodeHasTableID(node, indexInfo.getDstTableId())) {
      dstNode = node;
    }
  }
  if (srcNode != nullptr && dstNode != nullptr) {
    return {srcNode, dstNode};
  }
  return {};
}

// Label-dispatched reachability FILLs partition an ordered endpoint domain.
// Replacing a union-label path by only one partition would silently lose rows
// (including the zero-hop same-label partition). Require the complete product
// of endpoint labels, and choose one compatible definition for every pair.
std::optional<OrderedRecursiveCoverage> orderedRecursiveCoverage(
    const catalog::FillIndexAuxInfo& info, const PatternIR& matched,
    const QueryGraph& query, main::ClientContext* context) {
  const auto endpointPosition = [](const auto& definition, const std::string& name) {
    const auto& pattern = definition.getPatternIR();
    const auto found = pattern.nodeUniqNameToPos.find(name);
    return found == pattern.nodeUniqNameToPos.end() ? UINT64_MAX : found->second;
  };
  const auto source = endpointPosition(info, info.getSrcNodeUniqueName());
  const auto destination = endpointPosition(info, info.getDstNodeUniqueName());
  if (!info.usesWorkloadCompatibility() || info.getSourceQuery().empty() ||
      source >= matched.nodesInfo.size() || destination >= matched.nodesInfo.size() ||
      source == destination || matched.relsInfo.size() != 1 ||
      matched.nodesInfo[source].matchedIdx >= query.getNumQueryNodes() ||
      matched.nodesInfo[destination].matchedIdx >= query.getNumQueryNodes()) return std::nullopt;
  OrderedRecursiveCoverage result{
      query.getQueryNode(matched.nodesInfo[source].matchedIdx),
      query.getQueryNode(matched.nodesInfo[destination].matchedIdx), {}};
  const auto sourceLabels = result.src->getTableIDs();
  const auto destinationLabels = result.dst->getTableIDs();
  if (sourceLabels.empty() || destinationLabels.empty()) return std::nullopt;
  auto* catalog = context->getCatalog();
  auto* transaction = context->getTransaction();
  auto entries = catalog->getExtendedIndexEntries(transaction);
  filterAllowedRewriteTargets(entries);
  std::sort(entries.begin(), entries.end(), [](const auto* lhs, const auto* rhs) {
    return lhs->getName() < rhs->getName();
  });
  std::set<std::pair<common::table_id_t, common::table_id_t>> covered;
  for (const auto* entry : entries) {
    if (catalog->isExtendedIndexBuilding(entry->getName())) continue;
    const auto& sibling = entry->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    if (!sibling.isVariadicRelIndex() || !sibling.isEndpointSetReady() ||
        !sibling.usesWorkloadCompatibility() ||
        sibling.getSourceQuery().empty() ||
        sibling.getPredicateTemplates() != info.getPredicateTemplates() ||
        !sibling.getExistsPredicates().empty() ||
        sibling.getRecursiveRelLowerBound() != info.getRecursiveRelLowerBound() ||
        sibling.getRecursiveRelUpperBound() != info.getRecursiveRelUpperBound()) continue;
    const auto pair = std::make_pair<common::table_id_t, common::table_id_t>(
        sibling.getSrcTableId(), sibling.getDstTableId());
    if (covered.contains(pair) ||
        std::find(sourceLabels.begin(), sourceLabels.end(), pair.first) == sourceLabels.end() ||
        std::find(destinationLabels.begin(), destinationLabels.end(), pair.second) == destinationLabels.end()) continue;
    const auto siblingSource = endpointPosition(sibling, sibling.getSrcNodeUniqueName());
    const auto siblingDestination = endpointPosition(sibling, sibling.getDstNodeUniqueName());
    auto basePattern = info.getPatternIR();
    auto siblingPattern = sibling.getPatternIR();
    if (basePattern.nodesInfo.size() != siblingPattern.nodesInfo.size() ||
        basePattern.relsInfo.size() != siblingPattern.relsInfo.size() ||
        siblingSource >= siblingPattern.nodesInfo.size() ||
        siblingDestination >= siblingPattern.nodesInfo.size()) continue;
    const auto [same, ignored] = PatternIR::findMatch(
        basePattern, siblingPattern, entry->getName(), [&]() {
          return siblingPattern.nodesInfo[siblingSource].matchedIdx == source &&
              siblingPattern.nodesInfo[siblingDestination].matchedIdx == destination &&
              basePattern.relsInfo[0].edgeType == siblingPattern.relsInfo[0].edgeType;
        });
    (void)ignored;
    if (!same) continue;
    auto* table = catalog->getTableCatalogEntry(transaction, entry->getTableID());
    if (table == nullptr) continue;
    const auto& rel = table->constCast<catalog::RelTableCatalogEntry>();
    if (rel.getSrcTableID() != pair.first || rel.getDstTableID() != pair.second) continue;
    result.tables.push_back(table);
    covered.insert(pair);
  }
  for (const auto src : sourceLabels)
    for (const auto dst : destinationLabels)
      if (!covered.contains({src, dst})) return std::nullopt;
  return result;
}

// A newly materialized relation stores ordered RETURN endpoint pairs. Unlike
// a property on an existing same-label edge, its orientation does not depend
// on which way an undirected source edge happened to be traversed. Require
// explicit endpoint metadata and prove that the carrier is absent from the
// source; legacy or existing-edge definitions keep the direction guard.
bool hasOrderedDerivedRelEndpoints(
    const catalog::FillIndexAuxInfo& info, main::ClientContext* context) {
  if (info.getFillType() != FillEntryType::REL ||
      info.isFillUndirectedRel() || info.getSourceQuery().empty() ||
      !info.getTableUniqName().empty() ||
      info.getSrcNodeUniqueName().empty() ||
      info.getDstNodeUniqueName().empty() ||
      info.getSrcNodeUniqueName() == info.getDstNodeUniqueName()) {
    return false;
  }
  const auto* table = catalog::resolveFillTargetTable(info, *context);
  if (table == nullptr) return false;
  const auto& pattern = info.getPatternIR();
  if (std::any_of(pattern.relsInfo.begin(), pattern.relsInfo.end(),
                  [&](const auto& rel) {
                    return std::find(rel.relLabels.begin(), rel.relLabels.end(),
                                     table->getTableID()) != rel.relLabels.end();
                  })) return false;
  const auto endpointHasLabel = [&](const std::string& name, uint32_t label) {
    const auto pos = pattern.nodeUniqNameToPos.find(name);
    return pos != pattern.nodeUniqNameToPos.end() &&
        pos->second < pattern.nodesInfo.size() &&
        pattern.nodesInfo[pos->second].nodeLabels ==
            std::vector<common::oid_t>{label};
  };
  return endpointHasLabel(info.getSrcNodeUniqueName(), info.getSrcTableId()) &&
      endpointHasLabel(info.getDstNodeUniqueName(), info.getDstTableId());
}

// An ordered materialized carrier does not make a directed source cover an
// undirected request. The latter can contain both endpoint assignments, even
// for the same physical edge. Direction may differ only when schema domains
// prove the reverse assignment impossible. Apply the same proof in either
// direction so an undirected source cannot add rows to a directed request.
bool sourceDirectionsCoverMatchedRows(
    const PatternIR& source, const PatternIR& query,
    main::ClientContext* context) {
  for (const auto& edge : source.relsInfo) {
    if (edge.matchedIdx >= query.relsInfo.size() ||
        edge.srcNodeIdx >= source.nodesInfo.size() ||
        edge.dstNodeIdx >= source.nodesInfo.size()) return false;
    const auto& requested = query.relsInfo[edge.matchedIdx];
    if (edge.edgeType == requested.edgeType) continue;
    if (edge.relType != QueryRelType::NON_RECURSIVE ||
        requested.relType != QueryRelType::NON_RECURSIVE ||
        !((edge.edgeType == EdgeType::OUTGOING &&
           requested.edgeType == EdgeType::UNDIRECTED) ||
          (edge.edgeType == EdgeType::UNDIRECTED &&
           requested.edgeType == EdgeType::OUTGOING))) return false;
    const auto src = edge.edgeType == EdgeType::OUTGOING
        ? source.nodesInfo[edge.srcNodeIdx].matchedIdx : requested.srcNodeIdx;
    const auto dst = edge.edgeType == EdgeType::OUTGOING
        ? source.nodesInfo[edge.dstNodeIdx].matchedIdx : requested.dstNodeIdx;
    if (src >= query.nodesInfo.size() || dst >= query.nodesInfo.size() ||
        edge.relLabels.empty()) return false;
    const auto& srcLabels = query.nodesInfo[src].nodeLabels;
    const auto& dstLabels = query.nodesInfo[dst].nodeLabels;
    const auto contains = [](const auto& labels, auto id) {
      return std::find(labels.begin(), labels.end(), id) != labels.end();
    };
    for (const auto label : edge.relLabels) {
      const auto* table = context->getCatalog()->getTableCatalogEntry(
          context->getTransaction(), label);
      if (table == nullptr || table->getType() != CatalogEntryType::REL_TABLE_ENTRY)
        return false;
      const auto& physical = table->constCast<RelTableCatalogEntry>();
      if (contains(srcLabels, physical.getDstTableID()) &&
          contains(dstLabels, physical.getSrcTableID())) return false;
    }
  }
  return true;
}

bool hasEndpointSetContract(const FillIndexAuxInfo& info) {
  const auto& predicates = info.getPredicateTemplates();
  return std::find(predicates.begin(), predicates.end(), ENDPOINT_SET_CONTRACT) !=
      predicates.end();
}

bool hasRecursiveEndpointContract(const FillIndexAuxInfo& info) {
  const auto& predicates = info.getPredicateTemplates();
  return std::find(predicates.begin(), predicates.end(), RECURSIVE_ENDPOINT_CONTRACT) !=
      predicates.end();
}

std::optional<RecursiveEndpointEdge> recursiveEndpointEdge(
    const RelExpression& edge, size_t position) {
  if (edge.getRelType() != QueryRelType::VARIABLE_LENGTH_WALK &&
      edge.getRelType() != QueryRelType::VARIABLE_LENGTH_TRAIL &&
      edge.getRelType() != QueryRelType::VARIABLE_LENGTH_ACYCLIC) return std::nullopt;
  const auto* recursive = edge.getRecursiveInfo();
  if (recursive == nullptr || recursive->bindData == nullptr ||
      recursive->node == nullptr || recursive->nodeCopy == nullptr ||
      recursive->rel == nullptr || recursive->nodePredicate != nullptr ||
      recursive->relPredicate != nullptr ||
      recursive->bindData->weightPropertyExpr != nullptr) return std::nullopt;
  const auto sorted = [](auto values) {
    std::sort(values.begin(), values.end());
    values.erase(std::unique(values.begin(), values.end()), values.end());
    return values;
  };
  return RecursiveEndpointEdge{position, edge.getRelType(), edge.getDirectionType(),
      recursive->bindData->lowerBound, recursive->bindData->upperBound,
      recursive->bindData->semantic, sorted(edge.getTableIDs()),
      sorted(recursive->rel->getTableIDs()), sorted(recursive->node->getTableIDs()),
      sorted(recursive->nodeCopy->getTableIDs())};
}

// PatternIR retains topology but omits bounds and path semantics. Rebind the
// saved source with the normal label/type normalization and no index rewrite,
// then associate each typed path with its exact registered source position.
std::optional<std::vector<RecursiveEndpointEdge>> recursiveEndpointSource(
    const FillIndexAuxInfo& info, main::ClientContext* context) {
  if (!hasRecursiveEndpointContract(info) || info.getSourceQuery().empty() ||
      !info.getTargetColumns().empty() ||
      !hasOrderedDerivedRelEndpoints(info, context)) return std::nullopt;
  try {
    const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
    if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY)
      return std::nullopt;
    Binder sourceBinder(context);
    sourceBinder.setAllowIndexRewrite(false);
    const auto bound = sourceBinder.bind(*parsed[0]);
    const auto& regular = bound->constCast<BoundRegularQuery>();
    if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
        regular.getPostSingleQuery()) return std::nullopt;
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() == 0) return std::nullopt;
    const auto* part = query->getQueryPart(0);
    if (part->getNumReadingClause() != 1 ||
        part->getReadingClause(0)->getClauseType() != ClauseType::MATCH) return std::nullopt;
    const auto& match = part->getReadingClause(0)->constCast<BoundMatchClause>();
    const auto* graphs = match.getQueryGraphCollection();
    if (match.getMatchClauseType() != MatchClauseType::MATCH ||
        graphs->getNumQueryGraphs() != 1) return std::nullopt;
    const auto* graph = graphs->getQueryGraph(0);
    const auto source = convertGraphPatternToIR(*graph);
    const auto& pattern = info.getPatternIR();
    if (source.nodesInfo.size() != pattern.nodesInfo.size() ||
        source.relsInfo.size() != pattern.relsInfo.size()) return std::nullopt;
    for (size_t i = 0; i < source.nodesInfo.size(); ++i) {
      const auto& actual = source.nodesInfo[i];
      const auto& saved = pattern.nodesInfo[i];
      if (actual.varName != saved.varName) return std::nullopt;
      const bool endpoint = saved.uniqName == info.getSrcNodeUniqueName() ||
          saved.uniqName == info.getDstNodeUniqueName();
      if (endpoint) {
        for (const auto label : saved.nodeLabels)
          if (std::find(actual.nodeLabels.begin(), actual.nodeLabels.end(), label) ==
              actual.nodeLabels.end()) return std::nullopt;
      } else if (!PatternIR::labelsEqual(actual.nodeLabels, saved.nodeLabels))
        return std::nullopt;
    }
    std::vector<RecursiveEndpointEdge> contracts;
    const auto edges = graph->getQueryRels();
    for (size_t i = 0; i < source.relsInfo.size(); ++i) {
      const auto& actual = source.relsInfo[i];
      const auto& saved = pattern.relsInfo[i];
      if (actual.varName != saved.varName || actual.srcNodeIdx != saved.srcNodeIdx ||
          actual.dstNodeIdx != saved.dstNodeIdx || actual.edgeType != saved.edgeType ||
          actual.relType != saved.relType) return std::nullopt;
      if (actual.relType == QueryRelType::NON_RECURSIVE) continue;
      if (!PatternIR::labelsEqual(actual.relLabels, saved.relLabels)) return std::nullopt;
      auto contract = recursiveEndpointEdge(*edges[i], i);
      if (!contract) return std::nullopt;
      contracts.push_back(std::move(*contract));
    }
    if (contracts.empty()) return std::nullopt;
    return contracts;
  } catch (const std::exception&) {
    return std::nullopt;
  }
}

bool matchesRecursiveEndpointSource(
    const FillIndexAuxInfo& info, const PatternIR& matchedIndex,
    const PatternIR& queryIR, const BoundMatchClause& match,
    main::ClientContext* context) {
  const auto expected = recursiveEndpointSource(info, context);
  if (!expected) return false;
  const auto edges = match.getQueryGraphCollection()->getQueryRels();
  for (const auto& contract : *expected) {
    if (contract.position >= matchedIndex.relsInfo.size()) return false;
    const auto& relation = matchedIndex.relsInfo[contract.position];
    if (relation.matchedIdx >= queryIR.relsInfo.size()) return false;
    const auto& name = queryIR.relsInfo[relation.matchedIdx].uniqName;
    const auto actual = std::find_if(edges.begin(), edges.end(),
        [&](const auto& edge) { return edge->getUniqueName() == name; });
    if (actual == edges.end()) return false;
    const auto observed = recursiveEndpointEdge(**actual, contract.position);
    if (!observed || *observed != contract) return false;
  }
  return true;
}

// A bound value projected by the immediately preceding WITH is an input
// column here, even when its expression object still contains an older
// aggregate tree. Binder carries these scope values by shared-object identity;
// a newly bound expression can have the same structural unique name, so its
// name and type alone do not prove it is an input. Only current occurrences
// of those actual incoming objects are opaque to the local dependency proof.
std::unordered_set<const Expression*> carriedProjectionInputs(
    const NormalizedQueryPart& part, const NormalizedSingleQuery* wholeQuery) {
  std::unordered_set<const Expression*> result;
  if (wholeQuery == nullptr) return result;
  const NormalizedQueryPart* previous = nullptr;
  bool found = false;
  for (uint32_t i = 0; i < wholeQuery->getNumQueryParts(); ++i) {
    const auto* current = wholeQuery->getQueryPart(i);
    if (current == &part) { found = true; break; }
    previous = current;
  }
  if (!found || previous == nullptr || !previous->hasProjectionBody()) return result;
  const auto inputs = previous->getProjectionBody()->getProjectionExpressions();
  std::function<void(const std::shared_ptr<Expression>&)> visit = [&](const auto& value) {
    if (!value) return;
    if (std::any_of(inputs.begin(), inputs.end(), [&](const auto& input) {
          return input.get() == value.get() &&
                 input->getUniqueName() == value->getUniqueName() &&
                 input->getDataType() == value->getDataType();
        })) {
      result.insert(value.get());
      return;
    }
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*value)) visit(child);
  };
  if (part.hasProjectionBody()) {
    const auto* body = part.getProjectionBody();
    for (const auto& values : {body->getProjectionExpressions(), body->getGroupByExpressions(),
                               body->getOrderByExpressions()})
      for (const auto& value : values) visit(value);
  }
  visit(part.getProjectionBodyPredicate());
  for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
    const auto* clause = part.getReadingClause(i);
    if (clause->getClauseType() == ClauseType::MATCH)
      visit(clause->constCast<BoundMatchClause>().getPredicate());
  }
  return result;
}

std::optional<SplitRelPattern> splitFillAnchorRelationship(
    const PatternIR& fullPattern, const catalog::FillIndexAuxInfo& indexInfo,
    catalog::Catalog* catalog, const transaction::Transaction* transaction,
    const RelLabelMap& relLabels) {
  if (catalog == nullptr || indexInfo.getFillType() != FillEntryType::REL) {
    return std::nullopt;
  }
  size_t anchorRelPos = UINT64_MAX;
  for (size_t relPos = 0; relPos < fullPattern.relsInfo.size(); ++relPos) {
    const auto& rel = fullPattern.relsInfo[relPos];
    const auto isFillAnchor = std::any_of(
        rel.relLabels.begin(), rel.relLabels.end(), [&](const auto tableID) {
          auto* entry = catalog->getTableCatalogEntry(transaction, tableID);
          return entry != nullptr &&
                 tableLabel(entry, relLabels) ==
                     indexInfo.getTableName();
        });
    if (!isFillAnchor) {
      continue;
    }
    if (anchorRelPos != UINT64_MAX) {
      return std::nullopt;
    }
    anchorRelPos = relPos;
  }
  if (anchorRelPos == UINT64_MAX) {
    return std::nullopt;
  }

  auto interaction = fullPattern;
  interaction.relsInfo.erase(interaction.relsInfo.begin() + anchorRelPos);
  interaction.relUniqueNameToPos.clear();
  interaction.matchedNodeStarts.clear();
  for (auto& node : interaction.nodesInfo) {
    node.matchedIdx = UINT64_MAX;
    node.indexName.clear();
    node.undirected.clear();
    node.outgoing.clear();
    node.incoming.clear();
  }
  for (size_t relPos = 0; relPos < interaction.relsInfo.size(); ++relPos) {
    auto& rel = interaction.relsInfo[relPos];
    rel.matchedIdx = UINT64_MAX;
    rel.indexName.clear();
    interaction.relUniqueNameToPos[rel.uniqName] = relPos;
    if (rel.edgeType == EdgeType::UNDIRECTED) {
      interaction.nodesInfo[rel.srcNodeIdx].undirected.emplace_back(
          rel.dstNodeIdx, rel.relLabels);
      interaction.nodesInfo[rel.dstNodeIdx].undirected.emplace_back(
          rel.srcNodeIdx, rel.relLabels);
    } else {
      interaction.nodesInfo[rel.srcNodeIdx].outgoing.emplace_back(
          rel.dstNodeIdx, rel.relLabels);
      interaction.nodesInfo[rel.dstNodeIdx].incoming.emplace_back(
          rel.srcNodeIdx, rel.relLabels);
    }
  }
  return SplitRelPattern{std::move(interaction), anchorRelPos};
}

// Find anchor node position in the index PatternIR by table uniqName.
size_t findAnchorInIndexIR(const catalog::FillIndexAuxInfo& indexInfo) {
  auto& ir = indexInfo.getPatternIR();
  if (indexInfo.getFillType() == FillEntryType::REL) {
    auto src = ir.nodeUniqNameToPos.find(indexInfo.getSrcNodeUniqueName());
    return src == ir.nodeUniqNameToPos.end() ? 0 : src->second;
  }
  auto it = ir.nodeUniqNameToPos.find(indexInfo.getTableUniqName());
  if (it != ir.nodeUniqNameToPos.end()) {
    return it->second;
  }
  // Fallback: search by varName or tableName labels
  for (size_t i = 0; i < ir.nodesInfo.size(); ++i) {
    if (ir.nodesInfo[i].uniqName == indexInfo.getTableUniqName() ||
        ir.nodesInfo[i].varName == indexInfo.getTableVariableName()) {
      return i;
    }
  }
  NEUG_ASSERT(false && "Anchor node not found in index PatternIR");
  return 0;
}

std::optional<std::pair<std::string, std::string>>
findNodeBoundaryProperty(size_t indexNodePos,
                         const catalog::FillIndexAuxInfo& indexInfo,
                         main::ClientContext* context) {
  const auto& indexIR = indexInfo.getPatternIR();
  if (indexNodePos >= indexIR.nodesInfo.size()) {
    return std::nullopt;
  }
  const auto& node = indexIR.nodesInfo[indexNodePos];
  // Reconstruct a graph identity only from its declared primary key. An
  // ordinary property (even with the same storage type) can match several
  // vertices and would multiply the surviving suffix rows.
  if (context == nullptr || node.nodeLabels.size() != 1) return std::nullopt;
  const auto* source = context->getCatalog()->getTableCatalogEntry(
      context->getTransaction(), node.nodeLabels[0]);
  const auto* target = catalog::resolveFillTargetTable(indexInfo, *context);
  if (source == nullptr || target == nullptr ||
      source->getType() != CatalogEntryType::NODE_TABLE_ENTRY)
    return std::nullopt;
  const auto& primary = source->constCast<NodeTableCatalogEntry>().getPrimaryKeyDefinition();
  const auto& indexColumns = indexInfo.getIndexColumnInfos();
  const auto& targetColumns = indexInfo.getTargetColumns();
  for (size_t columnPos = 0;
       columnPos < indexColumns.size() && columnPos < targetColumns.size();
       ++columnPos) {
    const auto& column = indexColumns[columnPos];
    if (column->columnType == IndexColumnType::NODE_PROPERTY &&
        (column->nodeUnique == node.uniqName ||
         (!node.varName.empty() && column->nodeUnique == node.varName)) &&
        column->propertyName == primary.getName() &&
        target->containsProperty(targetColumns[columnPos]) &&
        target->getProperty(targetColumns[columnPos]).getType() == primary.getType()) {
      return std::make_pair(column->propertyName,
                            targetColumns[columnPos]);
    }
  }
  return std::nullopt;
}

void filterAllowedRewriteTargets(std::vector<IndexCatalogEntry*>& indexEntries) {
  // A staged COUNT/SUM materialization retains MATCH/OPTIONAL and grouping
  // boundaries in its source. Only the typed computation-prefix proof may
  // consume it; its merged PatternIR is not a canonical local row count.
  std::erase_if(indexEntries, [](const catalog::IndexCatalogEntry* entry) {
    return entry->getAuxInfo().cast<catalog::FillIndexAuxInfo>().isStagedPipeline();
  });
  // Optional per-compilation allowlist for experiments that must retain
  // other graph patterns online while keeping the shared catalog intact.
  // Tokens are table names (all target columns) or table.column names.
  if (const auto* allowedEnv =
          neug::fill::env(neug::fill::Flag::IndexRewriteAllowTargets);
      allowedEnv != nullptr && *allowedEnv != '\0') {
    std::unordered_set<std::string> allowedTargets;
    std::string_view remaining(allowedEnv);
    while (!remaining.empty()) {
      const auto comma = remaining.find(',');
      auto token = remaining.substr(0, comma);
      while (!token.empty() && std::isspace(static_cast<unsigned char>(token.front()))) {
        token.remove_prefix(1);
      }
      while (!token.empty() && std::isspace(static_cast<unsigned char>(token.back()))) {
        token.remove_suffix(1);
      }
      if (!token.empty()) {
        allowedTargets.emplace(token);
      }
      if (comma == std::string_view::npos) {
        break;
      }
      remaining.remove_prefix(comma + 1);
    }
    indexEntries.erase(
        std::remove_if(indexEntries.begin(), indexEntries.end(),
                       [&](IndexCatalogEntry* entry) {
          const auto& info = entry->getAuxInfoUnsafe()
                                 .cast<catalog::FillIndexAuxInfo>();
          if (allowedTargets.contains(info.getTableName())) {
            return false;
          }
          return std::none_of(
              info.getTargetColumns().begin(), info.getTargetColumns().end(),
              [&](const auto& column) {
                return allowedTargets.contains(info.getTableName() + "." + column);
              });
        }), indexEntries.end());
  }
  // Longest order: the route being tried may use indexes of one length only.
  std::erase_if(indexEntries, [](const IndexCatalogEntry* entry) {
    return !admitsIndex(*entry);
  });
}

}  // namespace rewriter_v4_detail

static void filterAllowedRewriteTargets(std::vector<IndexCatalogEntry*>& indexEntries);

}  // namespace binder
}  // namespace neug
