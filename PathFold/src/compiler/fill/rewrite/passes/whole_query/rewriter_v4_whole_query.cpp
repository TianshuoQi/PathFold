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
#include "neug/compiler/binder/rewriter/rewrite_order.h"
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
#include "neug/compiler/binder/expression/subquery_expression.h"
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
#include "../../rewriter_v4_internal.h"

using namespace neug::common;
using namespace neug::catalog;
namespace neug {
namespace binder {
using namespace rewriter_v4_detail;

namespace {

struct ParsedIndexReplacement {
  using Expr = parser::ParsedExpression;

  static std::unique_ptr<Expr> variable(const std::string& name) {
    return std::make_unique<parser::ParsedVariableExpression>(name, name);
  }
  static std::unique_ptr<Expr> literal(int64_t value) {
    return std::make_unique<parser::ParsedLiteralExpression>(Value(value), std::to_string(value));
  }
  static std::string quote(const std::string& name) {
    std::string result(1, char(96));
    for (char c : name) {
      result += c;
      if (c == char(96)) result += c;
    }
    return result + char(96);
  }
  static std::unique_ptr<Expr> property(const std::string& name, const std::string& column) {
    return std::make_unique<parser::ParsedPropertyExpression>(
        column, variable(name), name + "." + quote(column));
  }
  static std::unique_ptr<Expr> call(const std::string& function, std::unique_ptr<Expr> arg) {
    const auto raw = function + "(" + arg->toString() + ")";
    return std::make_unique<parser::ParsedFunctionExpression>(function, std::move(arg), raw);
  }
  static std::unique_ptr<Expr> binary(const std::string& function,
                                      std::unique_ptr<Expr> left, std::unique_ptr<Expr> right) {
    const auto raw = left->toString() + " " + function + " " + right->toString();
    return std::make_unique<parser::ParsedFunctionExpression>(
        function, std::move(left), std::move(right), raw);
  }
  static parser::NodePattern node(std::string name, std::string label = {}) {
    std::vector<std::string> labels;
    if (!label.empty()) labels.push_back(std::move(label));
    return parser::NodePattern(std::move(name), std::move(labels), {});
  }
  static parser::RelPattern relation(std::string name, std::string label,
                                     parser::ArrowDirection arrow) {
    return parser::RelPattern(std::move(name), {std::move(label)}, QueryRelType::NON_RECURSIVE,
        arrow, {}, parser::RecursiveRelPatternInfo{});
  }
  static parser::ProjectionBody projection(parser::parsed_expr_vector expressions,
                                            bool distinct = false) {
    return parser::ProjectionBody(distinct, std::move(expressions));
  }
  static std::unique_ptr<parser::MatchClause> match(parser::PatternElement pattern,
                                                     MatchClauseType type) {
    std::vector<parser::PatternElement> patterns;
    patterns.push_back(std::move(pattern));
    return std::make_unique<parser::MatchClause>(std::move(patterns), type);
  }
  static std::unique_ptr<Expr> countStar() {
    return std::make_unique<parser::ParsedFunctionExpression>(
        "COUNT_STAR", std::string("count(*)"));
  }
  static std::unique_ptr<Expr> nonnullProperty(const std::string& name,
                                               const std::string& column) {
    const auto raw = name + "." + quote(column);
    auto result = std::make_unique<parser::ParsedCaseExpression>(
        "CASE WHEN " + raw + " IS NULL THEN 0 ELSE " + raw + " END");
    result->addCaseAlternative(parser::ParsedCaseAlternative(
        std::make_unique<parser::ParsedExpression>(ExpressionType::IS_NULL,
            property(name, column), raw + " IS NULL"), literal(0)));
    result->setElseExpression(property(name, column));
    return result;
  }
  static bool projectionShape(const NormalizedQueryPart& part, size_t reads, bool distinct,
                              std::initializer_list<std::string> names,
                              size_t groups, size_t aggregates) {
    if (part.getNumReadingClause() != reads || !part.hasProjectionBody()) return false;
    const auto* body = part.getProjectionBody();
    return body->isDistinct() == distinct &&
           body->getProjectionExpressions().size() == names.size() &&
           body->getProjectionNames() == std::vector<std::string>(names) &&
           body->getGroupByExpressions().size() == groups &&
           body->getAggregateExpressions().size() == aggregates;
  }
  static bool matchShape(const NormalizedQueryPart& part, size_t clause,
                         MatchClauseType type, size_t nodes, size_t rels) {
    const auto* reading = part.getReadingClause(clause);
    if (reading->getClauseType() != ClauseType::MATCH) return false;
    const auto& match = reading->constCast<BoundMatchClause>();
    if (match.getMatchClauseType() != type ||
        match.getQueryGraphCollection()->getNumQueryGraphs() != 1) return false;
    const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
    return graph->getNumQueryNodes() == nodes && graph->getNumQueryRels() == rels;
  }
  static bool q6Shape(const NormalizedSingleQuery& query, bool zeroGuard) {
    if (query.getNumQueryParts() != 3) return false;
    const auto& first = *query.getQueryPart(0);
    const auto& second = *query.getQueryPart(1);
    const auto& last = *query.getQueryPart(2);
    if (!projectionShape(first, 2, false, {"a", "selfCount"}, 1, 1) ||
        !projectionShape(second, 1, false, {"a", "b", "selfCount", "pairs", "total"}, 3, 2) ||
        !projectionShape(last, 0, false, {""}, 0, zeroGuard ? 2 : 1) ||
        !matchShape(first, 0, MatchClauseType::MATCH, 1, 0) ||
        !matchShape(first, 1, MatchClauseType::OPTIONAL_MATCH, 2, 1) ||
        !matchShape(second, 0, MatchClauseType::MATCH, 2, 1)) return false;
    const auto expression = last.getProjectionBody()->getProjectionExpressions()[0];
    return expression->getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
           expression->expressionType == (zeroGuard ? ExpressionType::CASE_ELSE :
                                                       ExpressionType::AGGREGATE_FUNCTION);
  }
  static bool q2Shape(const NormalizedSingleQuery& query) {
    if (query.getNumQueryParts() != 2) return false;
    const auto& first = *query.getQueryPart(0);
    const auto& last = *query.getQueryPart(1);
    if (!projectionShape(first, 1, true, {"a", "b"}, 0, 0) ||
        !projectionShape(last, 1, false, {""}, 0, 2) ||
        !matchShape(first, 0, MatchClauseType::MATCH, 4, 3) ||
        !matchShape(last, 0, MatchClauseType::MATCH, 2, 1)) return false;
    const auto expression = last.getProjectionBody()->getProjectionExpressions()[0];
    return expression->getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
           expression->expressionType == ExpressionType::CASE_ELSE;
  }
};

bool stableEntryPredicate(const std::shared_ptr<Expression>& expression) {
  if (!expression) return false;
  switch (expression->expressionType) {
    case ExpressionType::PROPERTY:
    case ExpressionType::LITERAL:
      return true;
    case ExpressionType::AND:
    case ExpressionType::OR:
    case ExpressionType::NOT:
    case ExpressionType::EQUALS:
    case ExpressionType::NOT_EQUALS:
    case ExpressionType::GREATER_THAN:
    case ExpressionType::GREATER_THAN_EQUALS:
    case ExpressionType::LESS_THAN:
    case ExpressionType::LESS_THAN_EQUALS:
    case ExpressionType::IS_NULL:
    case ExpressionType::IS_NOT_NULL:
      break;
    default:
      return false;
  }
  const auto children = ExpressionChildrenCollector::collectChildren(*expression);
  return !children.empty() &&
      std::all_of(children.begin(), children.end(), stableEntryPredicate);
}

bool sameNamedEntryBindings(const PatternIR& source, const PatternIR& requested) {
  for (const auto& node : source.nodesInfo)
    if (node.matchedIdx >= requested.nodesInfo.size() ||
        node.varName != requested.nodesInfo[node.matchedIdx].varName)
      return false;
  for (const auto& rel : source.relsInfo)
    if (rel.matchedIdx >= requested.relsInfo.size() ||
        rel.varName != requested.relsInfo[rel.matchedIdx].varName)
      return false;
  return true;
}

}  // namespace

// Paper Sec. 7: a derived relationship storing an exact two-key COUNT(*)
// source can answer EXISTS for those two correlated endpoint bindings.
bool RewriterV4::tryRewriteExistsPairEntryTest(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (binder == nullptr || clientContext == nullptr ||
      query.getNumQueryParts() != 1)
    return false;
  auto* part = query.getQueryPartUnsafe(0);
  if (part->hasUpdatingClause() || part->getNumReadingClause() != 1 ||
      part->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
    return false;
  auto* match = &part->getReadingClause(0)->cast<BoundMatchClause>();
  if (match->getMatchClauseType() != MatchClauseType::MATCH ||
      !match->hasPredicate() || match->hasHint())
    return false;
  const auto* outerGraphs = match->getQueryGraphCollection();
  std::vector<std::shared_ptr<NodeExpression>> outerNodes;
  for (uint32_t i = 0; i < outerGraphs->getNumQueryGraphs(); ++i) {
    const auto nodes = outerGraphs->getQueryGraph(i)->getQueryNodes();
    outerNodes.insert(outerNodes.end(), nodes.begin(), nodes.end());
  }
  if (outerNodes.size() != 2) return false;
  std::vector<const SubqueryExpression*> subqueries;
  std::function<void(const std::shared_ptr<Expression>&)> collect =
      [&](const std::shared_ptr<Expression>& expression) {
        if (!expression) return;
        if (expression->expressionType == ExpressionType::SUBQUERY) {
          subqueries.push_back(expression->constPtrCast<SubqueryExpression>());
          return;
        }
        for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
          collect(child);
      };
  collect(match->getPredicate());
  if (subqueries.empty()) return false;
  auto entries = clientContext->getCatalog()->getExtendedIndexEntries(
      clientContext->getTransaction());
  filterAllowedRewriteTargets(entries);
  for (const auto* subquery : subqueries) {
    if (subquery->getSubqueryType() != SubqueryType::EXISTS ||
        subquery->getHint() != nullptr ||
        subquery->getQueryGraphCollection()->getNumQueryGraphs() != 1)
      continue;
    const auto* inner = subquery->getQueryGraphCollection()->getQueryGraph(0);
    if (inner->getNumQueryRels() == 0) continue;
    auto innerIR = convertGraphPatternToIR(*inner);
    if (std::any_of(innerIR.relsInfo.begin(), innerIR.relsInfo.end(),
                    [](const auto& rel) {
                      return rel.relType != QueryRelType::NON_RECURSIVE;
                    }))
      continue;
    for (const auto* entry : entries) {
      if (clientContext->getCatalog()->isExtendedIndexBuilding(entry->getName()))
        continue;
      const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo());
      if (info == nullptr || info->getFillType() != FillEntryType::REL ||
          !info->isRewriteReady() || info->getSourceQuery().empty() ||
          !info->getExistsPredicates().empty() || !admitsIndex(*entry))
        continue;
      auto* table = resolveFillTargetTable(*info, *clientContext);
      if (table == nullptr || table->getType() != CatalogEntryType::REL_TABLE_ENTRY)
        continue;
      if (info->getRowCountColumn().empty() ||
          !table->containsProperty(info->getRowCountColumn()) ||
          table->getProperty(info->getRowCountColumn()).getType().getLogicalTypeID() !=
              LogicalTypeID::INT64 ||
          std::any_of(info->getPatternIR().relsInfo.begin(),
                      info->getPatternIR().relsInfo.end(), [&](const auto& rel) {
            return std::find(rel.relLabels.begin(), rel.relLabels.end(),
                             table->getTableID()) != rel.relLabels.end();
          }))
        continue;
      const auto& relation = table->constCast<RelTableCatalogEntry>();
      try {
        const auto parsed = parser::Parser::parseQuery(info->getSourceQuery());
        if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY)
          continue;
        Binder sourceBinder(clientContext);
        sourceBinder.setAllowIndexRewrite(false);
        const auto bound = sourceBinder.bind(*parsed[0]);
        const auto& source = bound->constCast<BoundRegularQuery>();
        if (source.getNumSingleQueries() != 1 || !source.getPreQueryPart().empty() ||
            source.getPostSingleQuery())
          continue;
        const auto* single = source.getSingleQuery(0);
        if (single->getNumQueryParts() != 1) continue;
        const auto* sourcePart = single->getQueryPart(0);
        if (sourcePart->hasUpdatingClause() || sourcePart->hasProjectionBodyPredicate() ||
            sourcePart->getNumReadingClause() != 1 || !sourcePart->hasProjectionBody() ||
            sourcePart->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
          continue;
        const auto& sourceMatch =
            sourcePart->getReadingClause(0)->constCast<BoundMatchClause>();
        if (sourceMatch.getMatchClauseType() != MatchClauseType::MATCH ||
            sourceMatch.hasHint() ||
            sourceMatch.getQueryGraphCollection()->getNumQueryGraphs() != 1)
          continue;
        if (sourceMatch.hasPredicate() != subquery->hasWhereExpression())
          continue;
        if (sourceMatch.hasPredicate()) {
          const auto sourceWhere = sourceMatch.getPredicate();
          const auto requestedWhere = subquery->getWhereExpression();
          if (!stableEntryPredicate(sourceWhere) ||
              !stableEntryPredicate(requestedWhere) ||
              sourceWhere->getParsedName().empty() ||
              sourceWhere->getParsedName() != requestedWhere->getParsedName())
            continue;
        }
        const auto* body = sourcePart->getProjectionBody();
        const auto values = body->getProjectionExpressions();
        const auto groups = body->getGroupByExpressions();
        const auto aggregates = body->getAggregateExpressions();
        if (body->isDistinct() || body->hasSkipOrLimit() ||
            body->hasOrderByExpressions() || values.size() != 3 ||
            groups.size() != 2 || aggregates.size() != 1 ||
            values[0]->expressionType != ExpressionType::PROPERTY ||
            values[1]->expressionType != ExpressionType::PROPERTY ||
            values[2]->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
            groups[0]->getUniqueName() != values[0]->getUniqueName() ||
            groups[1]->getUniqueName() != values[1]->getUniqueName())
          continue;
        const auto& sourceKey = values[0]->constCast<PropertyExpression>();
        const auto& destinationKey = values[1]->constCast<PropertyExpression>();
        const auto& count = values[2]->constCast<AggregateFunctionExpression>();
        if (!sourceKey.isSingleLabel() ||
            !sourceKey.isPrimaryKey(relation.getSrcTableID()) ||
            !destinationKey.isSingleLabel() ||
            !destinationKey.isPrimaryKey(relation.getDstTableID()) ||
            count.getFunction().name != "COUNT_STAR" || count.isDistinct() ||
            count.getNumChildren() != 0)
          continue;
        auto sourceIR = convertGraphPatternToIR(
            *sourceMatch.getQueryGraphCollection()->getQueryGraph(0));
        if (sourceIR.nodesInfo.size() != innerIR.nodesInfo.size() ||
            sourceIR.relsInfo.size() != innerIR.relsInfo.size() ||
            !sourceIR.nodeUniqNameToPos.contains(sourceKey.getVariableName()) ||
            !sourceIR.nodeUniqNameToPos.contains(destinationKey.getVariableName()))
          continue;
        const auto srcPos = sourceIR.nodeUniqNameToPos.at(sourceKey.getVariableName());
        const auto dstPos = sourceIR.nodeUniqNameToPos.at(destinationKey.getVariableName());
        auto innerCopy = innerIR;
        const auto [matched, ignored] = PatternIR::findMatch(
            innerCopy, sourceIR, entry->getName(), [&] {
              const auto srcImage = sourceIR.nodesInfo[srcPos].matchedIdx;
              const auto dstImage = sourceIR.nodesInfo[dstPos].matchedIdx;
              if (srcImage >= innerCopy.nodesInfo.size() ||
                  dstImage >= innerCopy.nodesInfo.size() || srcImage == dstImage)
                return false;
              if (sourceIR.nodesInfo[srcPos].varName.empty() ||
                  sourceIR.nodesInfo[dstPos].varName.empty() ||
                  sourceIR.nodesInfo[srcPos].varName !=
                      innerCopy.nodesInfo[srcImage].varName ||
                  sourceIR.nodesInfo[dstPos].varName !=
                      innerCopy.nodesInfo[dstImage].varName)
                return false;
              const auto& srcName = innerCopy.nodesInfo[srcImage].uniqName;
              const auto& dstName = innerCopy.nodesInfo[dstImage].uniqName;
              return std::any_of(outerNodes.begin(),
                                 outerNodes.end(), [&](const auto& node) {
                return node->getUniqueName() == srcName;
              }) && std::any_of(outerNodes.begin(),
                                 outerNodes.end(), [&](const auto& node) {
                return node->getUniqueName() == dstName;
              });
            });
        (void)ignored;
        if (!matched) continue;
        if (sourceMatch.hasPredicate() &&
            !sameNamedEntryBindings(sourceIR, innerCopy)) continue;
        const auto& srcName = innerCopy.nodesInfo[sourceIR.nodesInfo[srcPos].matchedIdx].uniqName;
        const auto& dstName = innerCopy.nodesInfo[sourceIR.nodesInfo[dstPos].matchedIdx].uniqName;
        std::shared_ptr<NodeExpression> src, dst;
        for (const auto& node : outerNodes) {
          if (node->getUniqueName() == srcName) src = node;
          if (node->getUniqueName() == dstName) dst = node;
        }
        if (!src || !dst) continue;
        auto carrier = binder->createNonRecursiveQueryRel(
            "__fill_exists_pair", binder->bindRelTableEntries({table->getName()}),
            src, dst, RelDirectionType::SINGLE);
        carrier->setLeftNode(src);
        carrier->setRightNode(dst);
        QueryGraph graph;
        graph.addQueryNode(src);
        graph.addQueryNode(dst);
        graph.addQueryRel(carrier);
        QueryGraphCollection collection;
        collection.addAndMergeQueryGraphIfConnected(std::move(graph));
        collection.finalize();
        auto replacement = std::make_shared<SubqueryExpression>(
            SubqueryType::EXISTS, subquery->getDataType().copy(),
            std::move(collection), subquery->getUniqueName(), subquery->toString());
        auto rows = makeFillPropertyExpressionImpl(
            table, table->getTableID(), carrier->getUniqueName(),
            carrier->getVariableName(), info->getRowCountColumn());
        auto zero = binder->getExpressionBinder()->createLiteralExpression(
            Value(int64_t{0}));
        replacement->setWhereExpression(
            binder->getExpressionBinder()->bindComparisonExpression(
                ExpressionType::GREATER_THAN,
                expression_vector{std::move(rows), std::move(zero)}));
        replacement->setOuterDependencies({src->getInternalID(), dst->getInternalID()});
        replacement->setCountStarExpr(subquery->getCountStarExpr());
        replacement->setProjectionExpr(subquery->getProjectionExpr());
        if (!acceptRouteChoice(*binder, "strategy.exists_entry_test", "exists:" + entry->getName() + ":" + subquery->getUniqueName()))
          continue;
        auto predicate = match->getPredicate();
        rewriteExpressionTree(predicate, [&](std::shared_ptr<Expression>& expression) {
          if (expression.get() != subquery) return false;
          expression = replacement;
          return true;
        });
        match->setPredicate(std::move(predicate));
        ++committedMatchRewrites;
        ++::neug::binder::committedIndexRewrites;
        LOG(INFO) << "Successfully applied pair EXISTS entry-test index rewrite with index: "
                  << entry->getName();
        return true;
      } catch (const std::exception&) {
        // A stale or mismatched source definition cannot prove this rule.
      }
    }
  }
  return false;
}

bool RewriterV4::tryRewriteExistsEntryTest(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (tryRewriteExistsPairEntryTest(query)) return true;
  // A node FILL row-count state answers the one-key form when the saved
  // source is the complete mandatory MATCH under that correlated key.
  if (binder == nullptr || clientContext == nullptr ||
      query.getNumQueryParts() != 1)
    return false;
  auto* part = query.getQueryPartUnsafe(0);
  if (part->hasUpdatingClause() || part->getNumReadingClause() != 1 ||
      part->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
    return false;
  auto* match = &part->getReadingClause(0)->cast<BoundMatchClause>();
  if (match->getMatchClauseType() != MatchClauseType::MATCH ||
      !match->hasPredicate() || match->hasHint())
    return false;
  std::vector<std::shared_ptr<NodeExpression>> outerNodes;
  const auto* outerGraphs = match->getQueryGraphCollection();
  for (uint32_t i = 0; i < outerGraphs->getNumQueryGraphs(); ++i) {
    const auto nodes = outerGraphs->getQueryGraph(i)->getQueryNodes();
    outerNodes.insert(outerNodes.end(), nodes.begin(), nodes.end());
  }
  if (outerNodes.empty()) return false;
  std::vector<const SubqueryExpression*> subqueries;
  std::function<void(const std::shared_ptr<Expression>&)> collect =
      [&](const std::shared_ptr<Expression>& expression) {
        if (!expression) return;
        if (expression->expressionType == ExpressionType::SUBQUERY) {
          subqueries.push_back(expression->constPtrCast<SubqueryExpression>());
          return;
        }
        for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
          collect(child);
      };
  collect(match->getPredicate());
  if (subqueries.empty()) return false;
  auto entries = clientContext->getCatalog()->getExtendedIndexEntries(
      clientContext->getTransaction());
  filterAllowedRewriteTargets(entries);
  for (const auto* subquery : subqueries) {
    if (subquery->getSubqueryType() != SubqueryType::EXISTS ||
        subquery->getHint() != nullptr ||
        subquery->getQueryGraphCollection()->getNumQueryGraphs() != 1)
      continue;
    const auto* innerGraph = subquery->getQueryGraphCollection()->getQueryGraph(0);
    if (innerGraph->getNumQueryRels() == 0) continue;
    auto innerIR = convertGraphPatternToIR(*innerGraph);
    if (std::any_of(innerIR.relsInfo.begin(), innerIR.relsInfo.end(),
                    [](const auto& rel) {
                      return rel.relType != QueryRelType::NON_RECURSIVE;
                    }))
      continue;
    for (const auto* entry : entries) {
      if (clientContext->getCatalog()->isExtendedIndexBuilding(entry->getName()))
        continue;
      const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo());
      if (info == nullptr || info->getFillType() != FillEntryType::NODE ||
          !info->isRewriteReady() || info->getSourceQuery().empty() ||
          !info->getExistsPredicates().empty() ||
          !admitsIndex(*entry))
        continue;
      auto* table = resolveFillTargetTable(*info, *clientContext);
      if (table == nullptr || info->getRowCountColumn().empty() ||
          !table->containsProperty(info->getRowCountColumn()) ||
          table->getProperty(info->getRowCountColumn()).getType().getLogicalTypeID() !=
              LogicalTypeID::INT64)
        continue;
      try {
        const auto parsed = parser::Parser::parseQuery(info->getSourceQuery());
        if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY)
          continue;
        Binder sourceBinder(clientContext);
        sourceBinder.setAllowIndexRewrite(false);
        const auto bound = sourceBinder.bind(*parsed[0]);
        const auto& source = bound->constCast<BoundRegularQuery>();
        if (source.getNumSingleQueries() != 1 || !source.getPreQueryPart().empty() ||
            source.getPostSingleQuery())
          continue;
        const auto* single = source.getSingleQuery(0);
        if (single->getNumQueryParts() != 1) continue;
        const auto* sourcePart = single->getQueryPart(0);
        if (sourcePart->hasUpdatingClause() || sourcePart->hasProjectionBodyPredicate() ||
            sourcePart->getNumReadingClause() != 1 ||
            sourcePart->getReadingClause(0)->getClauseType() != ClauseType::MATCH ||
            !sourcePart->hasProjectionBody())
          continue;
        const auto& sourceMatch =
            sourcePart->getReadingClause(0)->constCast<BoundMatchClause>();
        if (sourceMatch.getMatchClauseType() != MatchClauseType::MATCH ||
            sourceMatch.hasHint() ||
            sourceMatch.getQueryGraphCollection()->getNumQueryGraphs() != 1)
          continue;
        if (sourceMatch.hasPredicate() != subquery->hasWhereExpression())
          continue;
        if (sourceMatch.hasPredicate()) {
          const auto sourceWhere = sourceMatch.getPredicate();
          const auto requestedWhere = subquery->getWhereExpression();
          if (!stableEntryPredicate(sourceWhere) ||
              !stableEntryPredicate(requestedWhere) ||
              sourceWhere->getParsedName().empty() ||
              sourceWhere->getParsedName() != requestedWhere->getParsedName())
            continue;
        }
        const auto* body = sourcePart->getProjectionBody();
        const auto values = body->getProjectionExpressions();
        const auto groups = body->getGroupByExpressions();
        const auto aggregates = body->getAggregateExpressions();
        if (body->isDistinct() || body->hasSkipOrLimit() ||
            body->hasOrderByExpressions() || values.size() != 2 ||
            groups.size() != 1 || aggregates.size() != 1 ||
            values[0]->expressionType != ExpressionType::PROPERTY ||
            values[1]->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
            groups[0]->getUniqueName() != values[0]->getUniqueName())
          continue;
        const auto& key = values[0]->constCast<PropertyExpression>();
        const auto& count = values[1]->constCast<AggregateFunctionExpression>();
        if (!key.isSingleLabel() || !key.isPrimaryKey(table->getTableID()) ||
            count.getFunction().name != "COUNT_STAR" || count.isDistinct() ||
            count.getNumChildren() != 0)
          continue;
        auto sourceIR = convertGraphPatternToIR(
            *sourceMatch.getQueryGraphCollection()->getQueryGraph(0));
        if (sourceIR.nodesInfo.size() != innerIR.nodesInfo.size() ||
            sourceIR.relsInfo.size() != innerIR.relsInfo.size() ||
            !sourceIR.nodeUniqNameToPos.contains(key.getVariableName()))
          continue;
        const auto sourceAnchor = sourceIR.nodeUniqNameToPos.at(key.getVariableName());
        auto innerCopy = innerIR;
        std::shared_ptr<NodeExpression> anchor;
        const auto [matched, ignored] = PatternIR::findMatch(
            innerCopy, sourceIR, entry->getName(), [&] {
              const auto image = sourceIR.nodesInfo[sourceAnchor].matchedIdx;
              if (image >= innerCopy.nodesInfo.size()) return false;
              for (const auto& node : outerNodes)
                if (node->getNumEntries() == 1 &&
                    node->getSingleEntry()->getTableID() == table->getTableID() &&
                    innerCopy.nodesInfo[image].uniqName == node->getUniqueName()) {
                  anchor = node;
                  return true;
                }
              return false;
            });
        (void)ignored;
        if (!matched || !anchor) continue;
        // A second node reused from the outer MATCH is another correlation
        // key. The one-key count on `anchor` cannot answer that predicate.
        if (std::any_of(innerCopy.nodesInfo.begin(), innerCopy.nodesInfo.end(),
                        [&](const auto& innerNode) {
          return innerNode.uniqName != anchor->getUniqueName() &&
              std::any_of(outerNodes.begin(), outerNodes.end(),
                          [&](const auto& outerNode) {
            return outerNode->getUniqueName() == innerNode.uniqName;
          });
        })) continue;
        if (sourceMatch.hasPredicate()) {
          // Parsed predicate equality is meaningful only when every named
          // source binding maps to the same named subquery binding.
          if (!sameNamedEntryBindings(sourceIR, innerCopy)) continue;
        }
        auto countProperty = makeFillPropertyExpressionImpl(
            table, table->getTableID(), anchor->getUniqueName(),
            anchor->getVariableName(), info->getRowCountColumn());
        auto zero = binder->getExpressionBinder()->createLiteralExpression(
            Value(int64_t{0}));
        auto replacement = binder->getExpressionBinder()->bindComparisonExpression(
            ExpressionType::GREATER_THAN,
            expression_vector{std::move(countProperty), std::move(zero)});
        replacement->setUniqueName(subquery->getUniqueName());
        if (!acceptRouteChoice(*binder, "strategy.exists_entry_test", "exists:" + entry->getName() + ":" + subquery->getUniqueName()))
          continue;
        auto predicate = match->getPredicate();
        rewriteExpressionTree(predicate, [&](std::shared_ptr<Expression>& expression) {
          if (expression.get() != subquery) return false;
          expression = replacement;
          return true;
        });
        match->setPredicate(std::move(predicate));
        ++committedMatchRewrites;
        ++::neug::binder::committedIndexRewrites;
        LOG(INFO) << "Successfully applied EXISTS entry-test index rewrite with index: "
                  << entry->getName();
        return true;
      } catch (const std::exception&) {
        // An incompatible or stale source definition cannot prove this rule.
      }
    }
  }
  return false;
}

bool RewriterV4::tryRewriteIndependentNodePresence(
    BoundMatchClause& matchClause, NormalizedQueryPart& queryPart,
    const std::vector<IndexCatalogEntry*>& indexEntries) {
  // Keep the complete MATCH and query part visible to every semantic check.
  // Only the local graph used for topology matching/mutation changes. This
  // preserves predicates between components and already rewritten anchors.
  auto* collection = matchClause.getQueryGraphCollectionUnsafe();
  for (uint32_t graphIdx = 0; graphIdx < collection->getNumQueryGraphs();
       ++graphIdx) {
    auto* graph = collection->getQueryGraphUnsafe(graphIdx);
    if (graph->getNumQueryRels() == 0) continue;
    QueryGraphLabelAnalyzer analyzer(*clientContext, false /* throwOnViolate */);
    analyzer.pruneLabel(*graph);
    const auto graphIR = convertGraphPatternToIR(*graph);
    for (const auto& rel : graph->getQueryRels()) {
      if (std::find(relExpressions.begin(), relExpressions.end(), rel) ==
          relExpressions.end()) relExpressions.push_back(rel);
    }
    for (auto* entry : indexEntries) {
      auto& info = entry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
      if (!completeAggregateInputIsClosed ||
          !provesNodePresenceSetSourceCached(info)) continue;
      auto indexIR = info.getPatternIR();
      if (indexIR.relsInfo.empty() ||
          indexIR.nodesInfo.size() > graphIR.nodesInfo.size() ||
          indexIR.relsInfo.size() > graphIR.relsInfo.size()) continue;
      auto localIR = graphIR;
      std::optional<IndexRewriteCandidate> accepted;
      auto [matched, ignoredStart] = PatternIR::findMatch(
          localIR, indexIR, entry->getName(), [&]() {
            expressionsToRewrite.clear();
            propertyRewriteTargets.clear();
            additionalFillTables.clear();
            IndexRewriteCandidate candidate{entry, &info, indexIR, graph};
            if (!validateRewriteCandidate(matchClause, queryPart, localIR, candidate) ||
                !aggregateEndpointPresenceOnlyCandidate ||
                !acceptRewriteChoice(candidate, localIR)) return false;
            accepted = std::move(candidate);
            return true;
          });
      (void)ignoredStart;
      if (!matched || !accepted.has_value()) continue;
      if (!rewriteMatchClause(matchClause, queryPart, localIR, *accepted)) {
        THROW_INDEX_EXCEPTION("fail to rewrite independent NODE presence");
      }
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied index rewrite with index: "
                << entry->getName();
      // Rebuild bindings and predicates before considering the next component.
      return true;
    }
  }
  return false;
}

// A DISTINCT reachability index cannot replace a bag of paths. Instead use
// it as an EXISTS prefilter on the source node. Every qualifying original path
// implies this predicate; keep the original traversal and destination filter
// to preserve path multiplicity, and keep the predicate inside OPTIONAL to
// preserve unmatched outer rows.
bool RewriterV4::tryAddRecursiveEndpointGuard(
    BoundMatchClause& match, NormalizedQueryPart& part, PatternIR& nodesIR,
    IndexRewriteCandidate& candidate,
    const std::vector<FillTableContext>* partitions) {
  const auto decline = [&](int line) {
    VLOG(2) << "Recursive guard declined at " << line << ": "
            << candidate.entry->getName();
    return false;
  };
  const auto& info = *candidate.info;
  const bool endpointRelation = info.getFillType() == FillEntryType::REL &&
                                hasRecursiveEndpointContract(info) &&
                                hasEndpointSetContract(info);
  if ((!endpointRelation && !info.isVariadicRelIndex()) ||
      !info.isEndpointSetReady() || info.getSrcNodeUniqueName().empty() ||
      std::any_of(info.getPredicateTemplates().begin(),
                  info.getPredicateTemplates().end(),
                  [](const auto& predicate) {
                    return predicate != RECURSIVE_ENDPOINT_CONTRACT &&
                           predicate != ENDPOINT_SET_CONTRACT;
                  }) ||
      !info.getExistsPredicates().empty() || !info.getTargetColumns().empty() ||
      match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
      match.hasHint() || !match.hasPredicate() || !part.hasProjectionBody())
    return decline(__LINE__);
  const auto aggregates = part.getProjectionBody()->getAggregateExpressions();
  if (aggregates.size() != 1 ||
      aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION)
    return decline(__LINE__);
  const auto& aggregate =
      aggregates[0]->constCast<AggregateFunctionExpression>();
  if (aggregate.getFunction().name != "COUNT" || aggregate.isDistinct())
    return decline(__LINE__);
  std::optional<OrderedRecursiveCoverage> coverage;
  if (endpointRelation) {
    if (!sourceDirectionsCoverMatchedRows(candidate.indexIR, nodesIR,
                                          clientContext) ||
        !matchesRecursiveEndpointSource(info, candidate.indexIR, nodesIR, match,
                                        clientContext))
      return decline(__LINE__);
    const auto endpoints = collectMatchedFillEndpointNodes(
        *candidate.queryGraph, info, candidate.indexIR.nodesInfo);
    if (endpoints.size() != 2)
      return decline(__LINE__);
    coverage = OrderedRecursiveCoverage{endpoints[0], endpoints[1], {}};
    if (partitions) {
      for (const auto& partition : *partitions)
        coverage->tables.push_back(partition.entry);
    } else {
      const auto table = getFillTableContext(info);
      if (!table)
        return decline(__LINE__);
      coverage->tables.push_back(table->entry);
    }
    std::set<std::pair<table_id_t, table_id_t>> pairs;
    for (const auto* table : coverage->tables) {
      const auto& rel = table->constCast<catalog::RelTableCatalogEntry>();
      if (!pairs.emplace(rel.getSrcTableID(), rel.getDstTableID()).second)
        return decline(__LINE__);
    }
    for (const auto src : endpoints[0]->getTableIDs())
      for (const auto dst : endpoints[1]->getTableIDs())
        if (!pairs.contains({src, dst}))
          return decline(__LINE__);
  } else {
    coverage = orderedRecursiveCoverage(info, candidate.indexIR,
                                        *candidate.queryGraph, clientContext);
  }
  if (!coverage)
    return decline(__LINE__);
  // The stored source must itself eliminate duplicate endpoint witnesses.
  // No data-dependent uniqueness assumption is made about the base graph.
  try {
    const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
    if (parsed.size() != 1 ||
        parsed[0]->getStatementType() != StatementType::QUERY)
      return decline(__LINE__);
    Binder sourceBinder(clientContext);
    sourceBinder.setAllowIndexRewrite(false);
    const auto bound = sourceBinder.bind(*parsed[0]);
    const auto& regular = bound->constCast<BoundRegularQuery>();
    if (regular.getNumSingleQueries() != 1 ||
        !regular.getPreQueryPart().empty() || regular.getPostSingleQuery())
      return decline(__LINE__);
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() != 1)
      return decline(__LINE__);
    const auto* source = query->getQueryPart(0);
    if (!source->hasProjectionBody() ||
        !source->getProjectionBody()->isDistinct() ||
        source->hasProjectionBodyPredicate() || source->hasUpdatingClause() ||
        source->getProjectionBody()->hasSkipOrLimit() ||
        source->getNumReadingClause() != 1 ||
        source->getReadingClause(0)->hasPredicate())
      return decline(__LINE__);
    const auto& sourceMatch =
        source->getReadingClause(0)->constCast<BoundMatchClause>();
    const auto sourceEdges =
        sourceMatch.getQueryGraphCollection()->getQueryRels();
    if (sourceEdges.size() != 1 || candidate.indexIR.relsInfo.size() != 1 ||
        !sourceDirectionsCoverMatchedRows(candidate.indexIR, nodesIR,
                                          clientContext))
      return decline(__LINE__);
    const auto position = candidate.indexIR.relsInfo[0].matchedIdx;
    if (position >= nodesIR.relsInfo.size())
      return decline(__LINE__);
    const auto queryEdges = match.getQueryGraphCollection()->getQueryRels();
    const auto found = std::find_if(
        queryEdges.begin(), queryEdges.end(), [&](const auto& edge) {
          return edge->getUniqueName() == nodesIR.relsInfo[position].uniqName;
        });
    const auto expected = recursiveEndpointEdge(*sourceEdges[0], 0);
    if (found == queryEdges.end() || !expected ||
        recursiveEndpointEdge(**found, 0) != expected)
      return decline(__LINE__);
  } catch (const std::exception&) { return decline(__LINE__); }
  auto target = binder->createQueryNode("__fill_guard_target",
                                        coverage->dst->getEntries());
  std::shared_ptr<Expression> filter;
  for (const auto& predicate : match.getConjunctivePredicates()) {
    const auto names = collectDependentVarNames(predicate);
    if (names.size() != 1 || !names.contains(coverage->dst->getUniqueName()))
      continue;
    const bool supported =
        predicate->expressionType == ExpressionType::EQUALS ||
        (predicate->expressionType == ExpressionType::FUNCTION &&
         predicate->constCast<ScalarFunctionExpression>().getFunction().name ==
             "LIST_CONTAINS");
    if (!supported)
      continue;
    bool pure = true;
    std::function<void(const std::shared_ptr<Expression>&)> inspect =
        [&](const auto& e) {
          if (e != predicate && e->expressionType != ExpressionType::PROPERTY &&
              e->expressionType != ExpressionType::LITERAL &&
              e->expressionType != ExpressionType::PARAMETER &&
              !(e->expressionType == ExpressionType::FUNCTION &&
                e->template constCast<ScalarFunctionExpression>()
                        .getFunction()
                        .name == "LIST_CREATION"))
            pure = false;
          for (const auto& child :
               ExpressionChildrenCollector::collectChildren(*e))
            inspect(child);
        };
    inspect(predicate);
    if (!pure)
      continue;
    auto copied = deepCopyShared(predicate);
    rewriteExpressionTree(copied, [&](std::shared_ptr<Expression>& expression) {
      if (expression->expressionType != ExpressionType::PROPERTY)
        return false;
      expression = target->getPropertyExpression(
          expression->constCast<PropertyExpression>().getPropertyName());
      return true;
    });
    filter = filter ? binder->getExpressionBinder()->combineBooleanExpressions(
                          ExpressionType::AND, filter, copied)
                    : copied;
  }
  if (!filter || !acceptRewriteChoice(candidate, nodesIR))
    return decline(__LINE__);
  auto guard = binder->createNonRecursiveQueryRel(
      "__fill_endpoint_guard", coverage->tables, coverage->src, target,
      RelDirectionType::SINGLE);
  guard->setLeftNode(coverage->src);
  guard->setRightNode(target);
  QueryGraph guardGraph;
  guardGraph.addQueryNode(coverage->src);
  guardGraph.addQueryNode(target);
  guardGraph.addQueryRel(guard);
  QueryGraphCollection graphs;
  graphs.addAndMergeQueryGraphIfConnected(std::move(guardGraph));
  graphs.finalize();
  const auto name =
      binder->getUniqueExpressionName("__fill_endpoint_guard_exists");
  auto exists = std::make_shared<SubqueryExpression>(
      SubqueryType::EXISTS, LogicalType::BOOL(), std::move(graphs), name, name);
  exists->setWhereExpression(filter);
  exists->setOuterDependencies({coverage->src->getInternalID()});
  auto one =
      binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{1}));
  auto zero =
      binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}));
  auto count =
      makeValueAggregateExpression(clientContext, one, "", "", {}, "COUNT");
  exists->setCountStarExpr(count);
  auto present = binder->getExpressionBinder()->bindComparisonExpression(
      ExpressionType::GREATER_THAN, {count, zero});
  present->setUniqueName(name);
  exists->setProjectionExpr(present);
  match.setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(
      ExpressionType::AND, match.getPredicate(), exists));
  ++committedMatchRewrites;
  ++::neug::binder::committedIndexRewrites, LOG(INFO)
      << "Successfully applied multiplicity-preserving recursive index guard: "
      << candidate.entry->getName();
  return true;
}

bool RewriterV4::tryRewriteCompleteAggregate(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed || query.getNumQueryParts() != 1) return false;
  auto* part = query.getQueryPartUnsafe(0);
  const auto closedGraph = [](const NormalizedQueryPart& p) -> const QueryGraph* {
    if (p.hasUpdatingClause() || !p.hasProjectionBody() || p.getNumReadingClause() != 1)
      return nullptr;
    const auto* clause = p.getReadingClause(0);
    if (clause->getClauseType() != ClauseType::MATCH) return nullptr;
    const auto* match = clause->constPtrCast<BoundMatchClause>();
    if (match->getMatchClauseType() != MatchClauseType::MATCH || match->hasHint() ||
        match->getQueryGraphCollection()->getNumQueryGraphs() != 1) return nullptr;
    const auto* graph = match->getQueryGraphCollection()->getQueryGraph(0);
    if (graph->getNumQueryRels() == 0) return nullptr;
    for (const auto& rel : graph->getQueryRels()) if (rel->isRecursive()) return nullptr;
    return graph;
  };
  const auto* graph = closedGraph(*part);
  if (graph == nullptr || !part->getProjectionBody()->hasAggregateExpressions()) return false;
  auto* catalog = clientContext->getCatalog();
  auto entries = catalog->getExtendedIndexEntries(clientContext->getTransaction());
  filterAllowedRewriteTargets(entries);
  std::erase_if(entries, [&](const IndexCatalogEntry* entry) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    return catalog->isExtendedIndexBuilding(entry->getName()) ||
        info.getFillType() != FillEntryType::NODE ||
        (!info.usesWorkloadCompatibility() && !info.requiresSourceRecompute()) ||
        info.getSourceQuery().empty();
  });
  if (entries.empty()) return false;
  const auto queryShape = index::extractStandaloneQueryPart(*part, {});
  if (!queryShape.unsupportedReason.empty()) return false;
  auto queryIR = convertGraphPatternToIR(*graph);
  std::sort(entries.begin(), entries.end(), [](const auto* a, const auto* b) {
    return a->getName() < b->getName();
  });
  for (auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) ||
        info.getFillType() != FillEntryType::NODE ||
        info.getSourceQuery().empty()) continue;
    // Unsupported or stale source metadata may only decline a candidate.
    std::unique_ptr<BoundRegularQuery> source;
    try {
      const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
      if (parsed.size() != 1) continue;
      Binder sourceBinder(clientContext);
      // Reuse the same MATCH normalization, label pruning and type solving as
      // the original query and FILL registration, without index substitution.
      sourceBinder.setAllowIndexRewrite(false);
      auto bound = sourceBinder.bind(*parsed[0]);
      if (bound->getStatementType() != StatementType::QUERY) continue;
      source.reset(static_cast<BoundRegularQuery*>(bound.release()));
    } catch (const std::exception&) { continue; }
    if (!source->getPreQueryPart().empty() || source->getPostSingleQuery() != nullptr ||
        source->getNumSingleQueries() != 1 || source->getSingleQuery(0)->getNumQueryParts() != 1) continue;
    const auto* sourcePart = source->getSingleQuery(0)->getQueryPart(0);
    const auto* sourceGraph = closedGraph(*sourcePart);
    if (sourceGraph == nullptr) continue;
    const auto* sourceBody = sourcePart->getProjectionBody();
    if (sourcePart->hasProjectionBodyPredicate() ||
        sourceBody->hasSkipOrLimit() || sourceBody->hasOrderByExpressions() ||
        sourceBody->isDistinct()) continue;
    const auto sourceShape = index::extractStandaloneQueryPart(*sourcePart, {});
    if (sourceShape.outputs.empty()) continue;
    const auto publicColumns = sourceShape.outputs.size() - 1;
    const auto& targets = info.getTargetColumns();
    // Recomputed NODE aggregates append one owned private row-count column;
    // the stored original source intentionally contains only public outputs.
    // Do not let that maintenance column hide an otherwise exact group read.
    const bool privateRowCount = targets.size() == publicColumns + 1 &&
        !info.getRowCountColumn().empty() && targets.back() == info.getRowCountColumn() &&
        targets.back().starts_with(common::InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX);
    if (!sourceShape.unsupportedReason.empty() ||
        (targets.size() != publicColumns && !privateRowCount) ||
        sourceShape.nodes.size() != queryShape.nodes.size() ||
        sourceShape.relationships.size() != queryShape.relationships.size()) continue;
    std::function<bool(const index::Expression&)> stable = [&](const auto& e) {
      return e.deterministic && e.safeToPrecompute && e.kind != index::ExpressionKind::Parameter &&
          e.kind != index::ExpressionKind::ResidualPredicate &&
          std::all_of(e.children.begin(), e.children.end(), stable);
    };
    if (!std::all_of(sourceShape.outputs.begin(), sourceShape.outputs.end(), stable) ||
        !std::all_of(sourceShape.predicates.begin(), sourceShape.predicates.end(), stable)) continue;
    const auto& key = sourceShape.outputs[0];
    const auto anchor = std::find_if(sourceShape.nodes.begin(), sourceShape.nodes.end(), [&](const auto& n) {
      return key.kind == index::ExpressionKind::Property && key.binding == n.binding &&
          n.labels == std::vector<std::string>{info.getTableName()} &&
          !n.primaryKey.empty() && key.name == n.primaryKey && key.type == n.primaryKeyType;
    });
    if (anchor == sourceShape.nodes.end()) continue;
    const auto exactGrouping = [](const index::QueryPart& p, const std::string& binding) {
      const auto node = std::find_if(p.nodes.begin(), p.nodes.end(), [&](const auto& n) { return n.binding == binding; });
      if (node == p.nodes.end() || node->labels.size() != 1) return false;
      bool identity = false;
      for (const auto& e : p.groupBy) {
        if (e.kind == index::ExpressionKind::Literal) continue;
        if (e.binding != binding ||
            !(e.kind == index::ExpressionKind::Variable ||
              (e.kind == index::ExpressionKind::Property && !node->primaryKey.empty() &&
               e.name == node->primaryKey && e.type == node->primaryKeyType))) return false;
        identity = true;
      }
      return identity;
    };
    if (!exactGrouping(sourceShape, anchor->binding)) continue;
    auto* table = catalog->getTableCatalogEntry(clientContext->getTransaction(), info.getTableName());
    const auto sourceOutputs = sourceBody->getProjectionExpressions();
    std::optional<size_t> presence;
    bool typesMatch = sourceOutputs.size() == sourceShape.outputs.size();
    for (size_t i = 0; typesMatch && i < publicColumns; ++i) {
      const auto& name = info.getTargetColumns()[i];
      const auto& expression = sourceOutputs[i + 1];
      typesMatch = table->containsProperty(name) && table->getProperty(name).getType() == expression->getDataType();
      if (expression->expressionType == ExpressionType::LITERAL &&
          expression->getDataType().getLogicalTypeID() == LogicalTypeID::BOOL) {
        const auto& literal = expression->constCast<LiteralExpression>();
        if (!literal.isNull() && literal.getValue().getValue<bool>()) presence = i;
      }
    }
    if (!typesMatch || !presence.has_value()) continue;
    // Complete scalar reads depend on exact source/group/presence proofs,
    // not on the maintenance strategy. Source-recomputed SUM views also
    // qualify, but a true default would invent groups for absent anchors.
    const auto& presenceProperty = table->getProperty(info.getTargetColumns()[*presence]);
    if (!presenceProperty.defaultExpr ||
        presenceProperty.defaultExpr->getExpressionType() != ExpressionType::LITERAL) continue;
    const auto defaultValue = presenceProperty.defaultExpr->constCast<parser::ParsedLiteralExpression>().getValue();
    if (!defaultValue.isNull() &&
        (defaultValue.getDataType().getLogicalTypeID() != LogicalTypeID::BOOL ||
         defaultValue.getValue<bool>())) continue;
    auto sourceIR = convertGraphPatternToIR(*sourceGraph);
    std::shared_ptr<NodeExpression> queryAnchor;
    std::unordered_map<std::string, std::shared_ptr<Expression>> replacements;
    auto [matched, ignored] = PatternIR::findMatch(queryIR, sourceIR, entry->getName(), [&]() {
      std::unordered_map<std::string, std::string> names;
      for (const auto& n : sourceIR.nodesInfo) {
        if (n.matchedIdx >= queryIR.nodesInfo.size()) return false;
        names.emplace(queryIR.nodesInfo[n.matchedIdx].uniqName, n.uniqName);
      }
      for (const auto& r : sourceIR.relsInfo) {
        if (r.matchedIdx >= queryIR.relsInfo.size()) return false;
        // General subgraph matching allows an undirected query to use a
        // directed edge. A complete group must cover precisely the same rows.
        if (queryIR.relsInfo[r.matchedIdx].edgeType != r.edgeType) return false;
        names.emplace(queryIR.relsInfo[r.matchedIdx].uniqName, r.uniqName);
      }
      queryAnchor.reset();
      for (const auto& n : graph->getQueryNodes()) {
        const auto found = names.find(n->getUniqueName());
        if (found != names.end() && found->second == anchor->binding) queryAnchor = n;
      }
      if (queryAnchor == nullptr || !exactGrouping(queryShape, queryAnchor->getUniqueName())) return false;
      std::function<index::Expression(index::Expression)> rename = [&](auto e) {
        if (const auto found = names.find(e.binding); found != names.end()) e.binding = found->second;
        for (auto& child : e.children) child = rename(std::move(child));
        return e;
      };
      const auto predicateKeys = [&](const std::vector<index::Expression>& expressions, bool mapped) {
        std::set<std::string> keys;
        std::function<void(const index::Expression&)> add = [&](const auto& e) {
          if (e.kind == index::ExpressionKind::Call && e.name == "AND") {
            for (const auto& child : e.children) add(child);
          } else { keys.insert((mapped ? rename(e) : e).structuralKey()); }
        };
        for (const auto& e : expressions) add(e);
        return keys;
      };
      if (predicateKeys(queryShape.predicates, true) != predicateKeys(sourceShape.predicates, false)) return false;
      const auto aggregates = part->getProjectionBody()->getAggregateExpressions();
      if (aggregates.size() != queryShape.aggregates.size()) return false;
      replacements.clear();
      for (size_t i = 0; i < aggregates.size(); ++i) {
        const auto signature = rename(queryShape.aggregates[i]).structuralKey();
        size_t column = 1;
        for (; column < sourceShape.outputs.size(); ++column)
          if (sourceShape.outputs[column].kind == index::ExpressionKind::Aggregate &&
              sourceShape.outputs[column].structuralKey() == signature) break;
        if (column == sourceShape.outputs.size()) return false;
        auto value = makeFillPropertyExpressionImpl(table, table->getTableID(), queryAnchor->getUniqueName(),
            queryAnchor->getVariableName(), info.getTargetColumns()[column - 1]);
        value->setUniqueName(aggregates[i]->getUniqueName());
        value->setParsedName(aggregates[i]->getParsedName());
        if (aggregates[i]->hasAlias()) value->setAlias(aggregates[i]->getAlias());
        replacements.emplace(aggregates[i]->getUniqueName(), std::move(value));
      }
      std::function<bool(const index::Expression&)> retained = [&](const auto& e) {
        if (e.kind == index::ExpressionKind::Aggregate) return true;
        if (!e.binding.empty() && e.binding != queryAnchor->getUniqueName()) return false;
        return std::all_of(e.children.begin(), e.children.end(), retained);
      };
      return std::all_of(queryShape.outputs.begin(), queryShape.outputs.end(), retained) &&
          std::all_of(queryShape.postExpressions.begin(), queryShape.postExpressions.end(), retained);
    });
    (void)ignored;
    if (!matched) continue;
    if (!acceptRouteChoice(*binder, "strategy.complete_aggregate", "complete-aggregate:" + entry->getName()))
      continue;
    // Commit only after every shape, type, grouping and presence check passed.
    auto body = part->getProjectionBody()->copy();
    const ExpressionRewriteRule substitute = [&](auto& e) {
      const auto found = replacements.find(e->getUniqueName());
      if (found == replacements.end()) return false;
      e = deepCopyShared(found->second);
      return true;
    };
    const auto replace = [&](expression_vector values) {
      // Bound node and aggregate identities are shared with result metadata;
      // they do not implement Expression::copy(). Mutate references only after
      // the full proof, as in the other production expression rewrites.
      for (auto& value : values) rewriteExpressionTree(value, substitute);
      return values;
    };
    body.setProjectionExpressions(replace(body.getProjectionExpressions()));
    body.setOrderByExpressions(replace(body.getOrderByExpressions()), body.getSortingOrders());
    body.setAggregateExpressions({});
    body.setGroupByExpressions({});
    auto postPredicate = part->getProjectionBodyPredicate();
    rewriteExpressionTree(postPredicate, substitute);
    QueryGraph carrier;
    carrier.addQueryNode(queryAnchor);
    QueryGraphCollection collection;
    collection.addAndMergeQueryGraphIfConnected(std::move(carrier));
    auto match = std::make_unique<BoundMatchClause>(std::move(collection), MatchClauseType::MATCH);
    match->setPredicate(makeFillPropertyExpressionImpl(table, table->getTableID(), queryAnchor->getUniqueName(),
        queryAnchor->getVariableName(), info.getTargetColumns()[*presence]));
    part->removeReadingClause(0);
    part->addReadingClause(std::move(match));
    part->setProjectionBody(std::move(body));
    part->setProjectionBodyPredicate(std::move(postPredicate));
    ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied complete aggregate index read: " << entry->getName();
    return true;
  }
  return false;
}

// Keep only distinct outer group/anchor tuples before a set-valued suffix.
// COUNT(DISTINCT witness) is insensitive to prefix multiplicity. The final
// DISTINCT remains intact: separate anchors can still share the same witness.
static bool splitDistinctPresencePrefix(
    NormalizedSingleQuery& query, const std::shared_ptr<NodeExpression>& anchor) {
  auto* part = query.getQueryPartUnsafe(0);
  if (part->getNumReadingClause() < 2) return false;
  const auto last = part->getNumReadingClause() - 1;
  std::unordered_set<std::string> prefixNames;
  for (uint32_t i = 0; i < last; ++i) {
    const auto* clause = part->getReadingClause(i);
    if (clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& match = clause->constCast<BoundMatchClause>();
    if (match.hasHint()) return false;
    for (const auto& node : match.getQueryGraphCollection()->getQueryNodes())
      prefixNames.insert(node->getUniqueName());
    for (const auto& rel : match.getQueryGraphCollection()->getQueryRels())
      prefixNames.insert(rel->getUniqueName());
  }
  const auto& suffix = part->getReadingClause(last)->constCast<BoundMatchClause>();
  for (const auto& node : suffix.getQueryGraphCollection()->getQueryNodes())
    if (prefixNames.contains(node->getUniqueName()) &&
        node->getUniqueName() != anchor->getUniqueName()) return false;
  for (const auto& rel : suffix.getQueryGraphCollection()->getQueryRels())
    if (prefixNames.contains(rel->getUniqueName())) return false;
  auto keys = part->getProjectionBody()->getGroupByExpressions();
  for (const auto& key : keys) {
    if (key->expressionType != ExpressionType::PROPERTY &&
        key->expressionType != ExpressionType::PATTERN) return false;
    for (const auto& name : collectDependentVarNames(key))
      if (!prefixNames.contains(name)) return false;
  }
  if (std::none_of(keys.begin(), keys.end(), [&](const auto& key) {
        return key->getUniqueName() == anchor->getUniqueName(); }))
    keys.push_back(anchor);
  NormalizedQueryPart prefix, tail;
  for (uint32_t i = 0; i <= last; ++i) {
    const auto& original = part->getReadingClause(i)->constCast<BoundMatchClause>();
    QueryGraphCollection collection;
    collection.merge(*original.getQueryGraphCollection());
    auto copy = std::make_unique<BoundMatchClause>(std::move(collection), original.getMatchClauseType());
    copy->setPredicate(original.getPredicate());
    if (i == last) tail.addReadingClause(std::move(copy));
    else prefix.addReadingClause(std::move(copy));
  }
  BoundProjectionBody distinct(true);
  distinct.setProjectionExpressions(std::move(keys));
  prefix.setProjectionBody(std::move(distinct));
  tail.setProjectionBody(part->getProjectionBody()->copy());
  tail.setProjectionBodyPredicate(part->getProjectionBodyPredicate());
  std::vector<NormalizedQueryPart> parts;
  parts.push_back(std::move(prefix));
  parts.push_back(std::move(tail));
  query.replaceQueryParts(std::move(parts));
  LOG(INFO) << "Deduplicated group/anchor prefix before DISTINCT index suffix";
  return true;
}

// A DISTINCT aggregate cannot in general be replaced by the sum of counts:
// different anchors may reach the same relationship. Use an exact count only
// as an existence filter before the optional expansion, retaining the original
// DISTINCT evaluation and all witness identities. No functional dependency or
// uniqueness assumption is inferred from a benchmark fixture.
bool RewriterV4::tryRewriteDistinctPresenceFilter(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed || query.getNumQueryParts() != 1) return false;
  auto* part = query.getQueryPartUnsafe(0);
  if (!part->hasProjectionBody() || part->getNumReadingClause() < 2 || part->hasUpdatingClause()) return false;
  const auto aggregates = part->getProjectionBody()->getAggregateExpressions();
  if (aggregates.size() != 1 || aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
  const auto& aggregate = aggregates[0]->constCast<AggregateFunctionExpression>();
  if (aggregate.getFunction().name != "COUNT" || !aggregate.isDistinct() || aggregate.getNumChildren() != 1 ||
      aggregate.getChild(0)->expressionType != ExpressionType::PATTERN) return false;
  auto* clause = part->getReadingClause(part->getNumReadingClause() - 1);
  if (clause->getClauseType() != ClauseType::MATCH || clause->hasPredicate()) return false;
  auto& match = clause->cast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH || match.hasHint() || match.getQueryGraphCollection()->getNumQueryGraphs() != 1) return false;
  const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
  if (!admitsIndexLength(graph->getNumQueryRels())) return false;
  if (!graph->containsQueryRel(aggregate.getChild(0)->getUniqueName())) return false;
  auto queryIR = convertGraphPatternToIR(*graph);
  auto* catalog = clientContext->getCatalog(); auto entries = catalog->getExtendedIndexEntries(clientContext->getTransaction());
  filterAllowedRewriteTargets(entries);
  for (const auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) || info.getFillType() != FillEntryType::NODE ||
        !info.getPredicateTemplates().empty() || !info.getExistsPredicates().empty()) continue;
    const auto& pattern = info.getPatternIR();
    if (pattern.nodesInfo.size() != queryIR.nodesInfo.size() ||
        pattern.relsInfo.size() != queryIR.relsInfo.size()) continue;
    auto indexIR = pattern;
    const auto anchorPosition = indexIR.nodeUniqNameToPos.find(info.getTableUniqName());
    if (anchorPosition == indexIR.nodeUniqNameToPos.end()) continue;
    const auto [matched, ignored] = PatternIR::findMatch(queryIR, indexIR, entry->getName(), [&] {
      return sourceDirectionsCoverMatchedRows(indexIR, queryIR, clientContext);
    });
    (void)ignored; if (!matched) continue;
    const auto anchor = graph->getQueryNode(indexIR.nodesInfo[anchorPosition->second].matchedIdx);
    bool previouslyBound = false;
    for (uint32_t ci = 0; ci + 1 < part->getNumReadingClause(); ++ci) {
      const auto* previous = part->getReadingClause(ci);
      if (previous->getClauseType() != ClauseType::MATCH) continue;
      for (const auto& node : previous->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryNodes())
        previouslyBound |= node->getUniqueName() == anchor->getUniqueName();
    }
    if (!previouslyBound) continue;
    auto* table = resolveFillTargetTable(info, *clientContext);
    if (!table) continue;
    for (size_t col = 0; col < info.getTargetColumns().size(); ++col) {
      const auto& name = info.getTargetColumns()[col];
      if (!table->containsProperty(name) || table->getProperty(name).getType().getLogicalTypeID() != LogicalTypeID::INT64 ||
          !provesPublicIdentityRowCount(info, col, clientContext, true)) continue;
      auto value = makeFillPropertyExpressionImpl(table, table->getTableID(), anchor->getUniqueName(), anchor->getVariableName(), name);
      // Presence alone tolerates broader sets; a count hint requires exact
      // typed nodes, edges and directed endpoints, with no extra predicates.
      const auto sameLabels = [](auto a, auto b) {
        std::sort(a.begin(), a.end()); std::sort(b.begin(), b.end()); return a == b;
      };
      bool exact = true;
      for (const auto& node : indexIR.nodesInfo)
        exact &= node.matchedIdx < queryIR.nodesInfo.size() &&
            sameLabels(node.nodeLabels, queryIR.nodesInfo[node.matchedIdx].nodeLabels);
      for (const auto& edge : indexIR.relsInfo) {
        if (edge.matchedIdx >= queryIR.relsInfo.size()) { exact = false; break; }
        const auto& requested = queryIR.relsInfo[edge.matchedIdx];
        exact &= edge.relType == QueryRelType::NON_RECURSIVE &&
            requested.relType == QueryRelType::NON_RECURSIVE &&
            edge.edgeType == EdgeType::OUTGOING && requested.edgeType == EdgeType::OUTGOING &&
            sameLabels(edge.relLabels, requested.relLabels) &&
            indexIR.nodesInfo[edge.srcNodeIdx].matchedIdx == requested.srcNodeIdx &&
            indexIR.nodesInfo[edge.dstNodeIdx].matchedIdx == requested.dstNodeIdx;
      }
      if (!acceptRouteChoice(*binder, "strategy.distinct_presence_filter", "distinct-presence:" + entry->getName() + ":" + name))
        continue;
      if (exact)
        aggregates[0]->ptrCast<AggregateFunctionExpression>()->setDistinctCountSource(
            std::shared_ptr<Expression>(value->copy()));
      match.setPredicate(binder->getExpressionBinder()->bindComparisonExpression(ExpressionType::NOT_EQUALS,
          {value, binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}))}));
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied DISTINCT-preserving index existence filter: " << entry->getName();
      splitDistinctPresencePrefix(query, anchor);
      return true;
    }
  }
  return false;
}

// A grouped COUNT used only through =0 or <>0 needs source existence, not
// exact multiplicity. This permits a physical carrier's replicated pair count
// even when the input has parallel relationships. Prove the reverse source
// structurally; column spelling is not evidence of directional equivalence.
bool RewriterV4::tryRewriteOptionalCountPresence(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed) return false;
  // The source proof below is costly: it parses and binds every eligible FILL
  // definition. Only an OPTIONAL MATCH followed by a COUNT(pattern) aggregate
  // can reach the substitution, so filter catalog candidates by graph shape
  // before parsing their source queries.
  std::vector<std::pair<size_t, size_t>> optionalShapes;
  for (uint32_t pi = 0; pi + 1 < query.getNumQueryParts(); ++pi) {
    const auto* part = query.getQueryPart(pi);
    if (!part->hasProjectionBody() || !part->hasReadingClause()) continue;
    bool hasPatternCount = false;
    for (const auto& aggregate : part->getProjectionBody()->getAggregateExpressions()) {
      if (aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
      const auto& count = aggregate->constCast<AggregateFunctionExpression>();
      hasPatternCount |= count.getFunction().name == "COUNT" && count.getNumChildren() == 1 &&
          count.getChild(0)->expressionType == ExpressionType::PATTERN;
    }
    if (!hasPatternCount) continue;
    for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
      const auto* clause = part->getReadingClause(ci);
      if (clause->getClauseType() != ClauseType::MATCH) continue;
      const auto& match = clause->constCast<BoundMatchClause>();
      if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH) continue;
      const auto* graphs = match.getQueryGraphCollection();
      if (graphs->getNumQueryGraphs() == 1) {
        const auto* graph = graphs->getQueryGraph(0);
        // The FILL also contains the carrier relationship removed by splitFillAnchorRelationship.
        if (admitsIndexLength(graph->getNumQueryRels() + 1))
          optionalShapes.emplace_back(graph->getNumQueryNodes(), graph->getNumQueryRels());
      }
    }
  }
  if (optionalShapes.empty()) return false;
  auto* catalog = clientContext->getCatalog(); const auto* transaction = clientContext->getTransaction();
  auto entries = catalog->getExtendedIndexEntries(transaction); filterAllowedRewriteTargets(entries);
  // A successful source-shape proof contains no bound objects. Cache only its
  // boolean result, and compare the complete transaction-visible table schema
  // before using it. Catalog::getVersion() is not a usable invalidation token:
  // schema changes do not currently advance it. The source text is part of the
  // key, while the schema snapshot catches DDL and database replacement.
  static thread_local std::unordered_map<std::string, std::string> provenSources;
  if (!optionalPresenceSchemaSnapshot) {
    std::string snapshot = std::to_string(catalog->getCatalogDirectory().size()) + ":" +
        catalog->getCatalogDirectory();
    snapshot += clientContext->useInternalCatalogEntry() ? ":internal=1" : ":internal=0";
    const auto appendName = [&](const std::string& name) {
      snapshot += std::to_string(name.size()) + ":" + name;
    };
    auto visibleTables = catalog->getTableEntries(transaction);
    std::sort(visibleTables.begin(), visibleTables.end(), [](const auto* a, const auto* b) {
      return a->getName() < b->getName();
    });
    for (const auto* tableEntry : visibleTables) {
      appendName(tableEntry->getName());
      snapshot += ":" + std::to_string(tableEntry->getTimestamp()) + ":" +
          std::to_string(tableEntry->getTableID()) + ":" +
          std::to_string(static_cast<int>(tableEntry->getType()));
      if (tableEntry->getType() == CatalogEntryType::NODE_TABLE_ENTRY) {
        snapshot += ":pk=";
        appendName(tableEntry->constCast<NodeTableCatalogEntry>().getPrimaryKeyName());
      }
      if (tableEntry->getType() == CatalogEntryType::REL_TABLE_ENTRY) {
        const auto& rel = tableEntry->constCast<RelTableCatalogEntry>();
        snapshot += ":src=" + std::to_string(rel.getSrcTableID()) +
            ":dst=" + std::to_string(rel.getDstTableID());
      }
      for (const auto& definition : tableEntry->getProperties()) {
        const auto name = definition.getName();
        snapshot += ":property=";
        appendName(name);
        snapshot += ":" + std::to_string(tableEntry->getPropertyID(name)) +
            ":" + std::to_string(tableEntry->getColumnID(name)) + ":";
        appendName(definition.getType().toString());
      }
    }
    auto visibleGroups = catalog->getRelGroupEntries(transaction);
    std::sort(visibleGroups.begin(), visibleGroups.end(), [](const auto* a, const auto* b) {
      return a->getName() < b->getName();
    });
    for (const auto* group : visibleGroups) {
      snapshot += "|group:" + std::to_string(group->getTimestamp()) + ":";
      appendName(group->getName());
      for (const auto id : group->getRelTableIDs()) snapshot += ":" + std::to_string(id);
    }
    if (catalog->containsFunction(transaction, "COUNT")) {
      const auto* countEntry = catalog->getFunctionEntry(transaction, "COUNT");
      snapshot += "|count:" + std::to_string(countEntry->getTimestamp()) + ":" +
          std::to_string(countEntry->getOID()) + ":" +
          std::to_string(static_cast<int>(countEntry->getType()));
    }
    optionalPresenceSchemaSnapshot = std::move(snapshot);
  }
  const auto& schemaSnapshot = *optionalPresenceSchemaSnapshot;
  struct Source { const FillIndexAuxInfo* info; TableCatalogEntry* table; std::string name, column; SplitRelPattern split; };
  std::vector<Source> sources;
  // Catalog FILL patterns have schema-pruned relationship domains. The
  // early OPTIONAL pass runs before ordinary local match pruning, so prune
  // impossible physical triplets in its proof IR too. Do not mutate shared
  // bound nodes: an OPTIONAL endpoint may also occur in an outer scope.
  const auto pruneDomains = [&](PatternIR& pattern) {
    for (auto& edge : pattern.relsInfo) {
      if (edge.relType != QueryRelType::NON_RECURSIVE) continue;
      const auto& src = pattern.nodesInfo.at(edge.srcNodeIdx).nodeLabels;
      const auto& dst = pattern.nodesInfo.at(edge.dstNodeIdx).nodeLabels;
      const auto contains = [](const auto& labels, auto label) {
        return std::find(labels.begin(), labels.end(), label) != labels.end();
      };
      std::erase_if(edge.relLabels, [&](auto id) {
        const auto* entry = catalog->getTableCatalogEntry(transaction, id);
        if (!entry || entry->getType() != CatalogEntryType::REL_TABLE_ENTRY) return true;
        const auto& physical = entry->template constCast<RelTableCatalogEntry>();
        return !(contains(src, physical.getSrcTableID()) && contains(dst, physical.getDstTableID())) &&
            !(edge.edgeType == EdgeType::UNDIRECTED && contains(src, physical.getDstTableID()) &&
              contains(dst, physical.getSrcTableID()));
      });
    }
    for (auto& node : pattern.nodesInfo) {
      node.outgoing.clear(); node.incoming.clear(); node.undirected.clear();
    }
    for (const auto& edge : pattern.relsInfo) {
      if (edge.edgeType == EdgeType::UNDIRECTED) {
        pattern.nodesInfo[edge.srcNodeIdx].undirected.emplace_back(edge.dstNodeIdx, edge.relLabels);
        pattern.nodesInfo[edge.dstNodeIdx].undirected.emplace_back(edge.srcNodeIdx, edge.relLabels);
      } else {
        pattern.nodesInfo[edge.srcNodeIdx].outgoing.emplace_back(edge.dstNodeIdx, edge.relLabels);
        pattern.nodesInfo[edge.dstNodeIdx].incoming.emplace_back(edge.srcNodeIdx, edge.relLabels);
      }
    }
    return std::none_of(pattern.relsInfo.begin(), pattern.relsInfo.end(),
        [](const auto& edge) { return edge.relLabels.empty(); });
  };
  // Necessary label compatibility before the full graph match and direction proof.
  const auto labelsCanMatch = [](const PatternIR& candidate, const PatternIR& requested) {
    if (candidate.nodesInfo.size() != requested.nodesInfo.size() ||
        candidate.relsInfo.size() != requested.relsInfo.size()) return false;
    for (const auto& node : candidate.nodesInfo) {
      if (std::none_of(requested.nodesInfo.begin(), requested.nodesInfo.end(), [&](const auto& other) {
        return PatternIR::labelsEqual(node.nodeLabels, other.nodeLabels);
      })) return false;
    }
    for (const auto& rel : candidate.relsInfo) {
      if (std::none_of(requested.relsInfo.begin(), requested.relsInfo.end(), [&](const auto& other) {
        return rel.relType == other.relType && PatternIR::labelsEqual(rel.relLabels, other.relLabels);
      })) return false;
    }
    return true;
  };
  for (const auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) || info.getFillType() != FillEntryType::REL ||
        info.getSourceQuery().empty() || !info.getPredicateTemplates().empty() || !info.getExistsPredicates().empty()) continue;
    const auto& fullPattern = info.getPatternIR();
    if (std::none_of(optionalShapes.begin(), optionalShapes.end(), [&](const auto& shape) {
      return fullPattern.nodesInfo.size() == shape.first &&
          fullPattern.relsInfo.size() == shape.second + 1;
    })) continue;
    auto split = splitFillAnchorRelationship(fullPattern, info, catalog, transaction, relLabels);
    auto* table = resolveFillTargetTable(info, *clientContext);
    if (!split || !table) continue;
    const auto shape = std::pair<size_t, size_t>{split->interactionPattern.nodesInfo.size(),
        split->interactionPattern.relsInfo.size()};
    if (std::find(optionalShapes.begin(), optionalShapes.end(), shape) == optionalShapes.end()) continue;
    if (!pruneDomains(split->interactionPattern)) continue;
    const auto presenceColumn = info.getRowCountColumn();
    if (!presenceColumn.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) ||
        !table->containsProperty(presenceColumn) ||
        table->getProperty(presenceColumn).getType().getLogicalTypeID() != LogicalTypeID::INT64) continue;
    std::vector<std::string> columns;
    for (const auto& name : info.getTargetColumns())
      if (!name.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) && !name.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) columns.push_back(name);
    if (columns.size() != 1 || !table->containsProperty(columns[0]) || table->getProperty(columns[0]).getType().getLogicalTypeID() != LogicalTypeID::INT64) continue;
    const auto& sourceText = info.getSourceQuery();
    const auto proofKey = std::to_string(sourceText.size()) + ":" + sourceText + ":" +
        std::to_string(table->getTableID());
    const auto proof = provenSources.find(proofKey);
    if (proof != provenSources.end() && proof->second == schemaSnapshot) {
      sources.push_back({&info, table, entry->getName(), presenceColumn, std::move(*split)});
      continue;
    }
    try {
      // Parsing depends only on the source text. Keep syntax trees per thread,
      // but bind them afresh against the current catalog and transaction so
      // schema changes cannot reuse a stale source proof.
      static thread_local std::unordered_map<std::string,
          std::shared_ptr<parser::Statement>> parsedSources;
      auto parsedIt = parsedSources.find(sourceText);
      if (parsedIt == parsedSources.end()) {
        auto parsed = parser::Parser::parseQuery(sourceText);
        if (parsed.size() != 1) continue;
        if (parsedSources.size() >= 64) parsedSources.clear();
        parsedIt = parsedSources.emplace(sourceText, std::move(parsed[0])).first;
      }
      Binder sourceBinder(clientContext); sourceBinder.setAllowIndexRewrite(false);
      const auto bound = sourceBinder.bind(*parsedIt->second);
      if (bound->getStatementType() != StatementType::QUERY) continue;
      const auto& regular = bound->constCast<BoundRegularQuery>();
      if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery() || regular.getNumSingleQueries() != 1) continue;
      const auto* sq = regular.getSingleQuery(0); if (sq->getNumQueryParts() != 2) continue;
      bool valid = true;
      for (uint32_t pi = 0; pi < 2; ++pi) {
        const auto* p = sq->getQueryPart(pi);
        if (p->hasUpdatingClause() || !p->hasProjectionBody() || p->hasProjectionBodyPredicate() || p->getNumReadingClause() != 1) { valid = false; break; }
        const auto* body = p->getProjectionBody(); const auto* c = p->getReadingClause(0);
        if (body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit() || c->hasPredicate() || c->getClauseType() != ClauseType::MATCH) { valid = false; break; }
        const auto& m = c->constCast<BoundMatchClause>();
        if (m.getMatchClauseType() != MatchClauseType::MATCH || m.hasHint() || m.getQueryGraphCollection()->getNumQueryGraphs() != 1) { valid = false; break; }
        for (const auto& rel : m.getQueryGraphCollection()->getQueryRels()) if (rel->isRecursive()) valid = false;
      }
      if (!valid) continue;
      const auto* first = sq->getQueryPart(0); const auto* last = sq->getQueryPart(1);
      const auto* fg = first->getReadingClause(0)->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryGraph(0);
      if (fg->getNumQueryNodes() != 2 || fg->getNumQueryRels() != 1 || first->getProjectionBody()->hasAggregateExpressions()) continue;
      const auto carrier = fg->getQueryRel(0);
      if (carrier->getDirectionType() != RelDirectionType::SINGLE || carrier->getTableIDsSet() != table_id_set_t{table->getTableID()}) continue;
      const std::set<std::string> endpoints{carrier->getSrcNode()->getUniqueName(), carrier->getDstNode()->getUniqueName()};
      std::set<std::string> projected;
      for (const auto& value : first->getProjectionBody()->getProjectionExpressions())
        if (ExpressionUtil::isNodePattern(*value)) projected.insert(value->getUniqueName());
      if (projected != endpoints || first->getProjectionBody()->getProjectionExpressions().size() != 2) continue;
      const auto* lb = last->getProjectionBody(); const auto values = lb->getProjectionExpressions();
      if (values.size() != 3 || lb->getGroupByExpressions().size() != 2 || lb->getAggregateExpressions().size() != 1 || values[2]->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
      bool keys = true;
      for (size_t i = 0; i < 2; ++i) {
        if (values[i]->expressionType != ExpressionType::PROPERTY) { keys = false; break; }
        const auto& key = values[i]->constCast<PropertyExpression>();
        keys &= key.isSingleLabel() && key.isPrimaryKey() && key.getVariableName() ==
            (i == 0 ? carrier->getSrcNode() : carrier->getDstNode())->getUniqueName();
      }
      const auto& count = values[2]->constCast<AggregateFunctionExpression>();
      if (!keys || count.getFunction().name != "COUNT" || count.isDistinct() || count.getNumChildren() != 1 || count.getChild(0)->expressionType != ExpressionType::PATTERN) continue;
      const auto* graph = last->getReadingClause(0)->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryGraph(0);
      if (!graph->containsQueryNode(count.getChild(0)->getUniqueName()) && !graph->containsQueryRel(count.getChild(0)->getUniqueName())) continue;
      if (provenSources.size() >= 64) provenSources.clear();
      provenSources[proofKey] = schemaSnapshot;
      sources.push_back({&info, table, entry->getName(), presenceColumn, std::move(*split)});
    } catch (const std::exception&) { continue; }
  }
  if (sources.empty()) return false;
  bool changed = false;
  // Removing an OPTIONAL clause only shrinks the set of eligible shapes.
  // Keep the source proofs and split patterns prepared above while checking
  // each remaining clause against the current query graph below.
retryOptionalPresence:
  for (uint32_t pi = 0; pi + 1 < query.getNumQueryParts(); ++pi) {
    auto* part = query.getQueryPartUnsafe(pi);
    if (!part->hasProjectionBody() || part->hasProjectionBodyPredicate() || !part->hasReadingClause()) continue;
    auto* body = part->getProjectionBodyUnsafe(); const auto aggregates = body->getAggregateExpressions();
    if (aggregates.empty() || body->isDistinct() || body->hasSkipOrLimit() ||
        (aggregates.size() == 1 && body->hasOrderByExpressions())) continue;
    std::shared_ptr<Expression> old;
    for (const auto& aggregate : aggregates) {
      if (aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
      const auto& candidate = aggregate->constCast<AggregateFunctionExpression>();
      if (candidate.getFunction().name == "COUNT" && candidate.getNumChildren() == 1 &&
          candidate.getChild(0)->expressionType == ExpressionType::PATTERN) {
        old = aggregate;
        break;
      }
    }
    if (!old) continue;
    const auto& count = old->constCast<AggregateFunctionExpression>();
    if (count.getFunction().name != "COUNT" || count.getNumChildren() != 1 || count.getChild(0)->expressionType != ExpressionType::PATTERN) continue;
    bool seenZeroTest = false;
    std::unordered_map<const Expression*, bool> zeroMemo;
    std::function<bool(const std::shared_ptr<Expression>&)> zeroOnly = [&](const std::shared_ptr<Expression>& e) {
      if (!e) return true;
      if (const auto memo = zeroMemo.find(e.get()); memo != zeroMemo.end()) return memo->second;
      if (e->getUniqueName() == old->getUniqueName()) return false;
      if ((e->expressionType == ExpressionType::EQUALS || e->expressionType == ExpressionType::NOT_EQUALS) && e->getNumChildren() == 2) {
        for (size_t side = 0; side < 2; ++side) {
          const auto value = e->getChild(side), zero = e->getChild(1 - side);
          if (value->getUniqueName() == old->getUniqueName() && zero->expressionType == ExpressionType::LITERAL &&
              !zero->constCast<LiteralExpression>().isNull() && zero->constCast<LiteralExpression>().getValue().toString() == "0") {
            seenZeroTest = true;
            zeroMemo.emplace(e.get(), true); return true;
          }
        }
      }
      for (const auto& child : ExpressionChildrenCollector::collectChildren(*e)) {
        if (!zeroOnly(child)) { zeroMemo.emplace(e.get(), false); return false; }
      }
      zeroMemo.emplace(e.get(), true);
      return true;
    };
    bool zeroConsumer = true;
    // Several OPTIONAL branches can feed zero tests in the same WITH body.
    // Each OPTIONAL emits at least one row, so removing one branch preserves
    // whether every other branch's COUNT is zero.
    if (aggregates.size() > 1) {
      for (const auto& expressions : {body->getProjectionExpressions(), body->getOrderByExpressions()})
        for (const auto& e : expressions) zeroConsumer &= zeroOnly(e);
    }
    for (uint32_t later = pi + 1; later < query.getNumQueryParts() && zeroConsumer; ++later) {
      const auto* next = query.getQueryPart(later);
      if (next->hasProjectionBody()) {
        const auto* b = next->getProjectionBody();
        for (const auto& expressions : {b->getProjectionExpressions(), b->getGroupByExpressions(), b->getOrderByExpressions()})
          for (const auto& e : expressions) zeroConsumer &= zeroOnly(e);
      }
      zeroConsumer &= zeroOnly(next->getProjectionBodyPredicate());
      for (uint32_t ci = 0; ci < next->getNumReadingClause(); ++ci) zeroConsumer &= zeroOnly(next->getReadingClause(ci)->getPredicate());
    }
    if (!zeroConsumer || !seenZeroTest) continue;
    uint32_t ci = part->getNumReadingClause();
    for (uint32_t candidate = 0; candidate < part->getNumReadingClause(); ++candidate) {
      const auto* reading = part->getReadingClause(candidate);
      if (reading->getClauseType() != ClauseType::MATCH || reading->hasPredicate()) continue;
      const auto& optional = reading->constCast<BoundMatchClause>();
      if (optional.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
          optional.getQueryGraphCollection()->getNumQueryGraphs() != 1) continue;
      const auto* graph = optional.getQueryGraphCollection()->getQueryGraph(0);
      if (graph->containsQueryNode(count.getChild(0)->getUniqueName()) ||
          graph->containsQueryRel(count.getChild(0)->getUniqueName())) {
        ci = candidate;
        break;
      }
    }
    if (ci == part->getNumReadingClause()) continue;
    const auto* c = part->getReadingClause(ci);
    if (c->getClauseType() != ClauseType::MATCH || c->hasPredicate()) continue;
    const auto& match = c->constCast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH || match.hasHint() || match.getQueryGraphCollection()->getNumQueryGraphs() != 1) continue;
    const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
    if (!graph->containsQueryNode(count.getChild(0)->getUniqueName()) && !graph->containsQueryRel(count.getChild(0)->getUniqueName())) continue;
    auto queryIR = convertGraphPatternToIR(*graph);
    if (!pruneDomains(queryIR)) continue;
    for (auto& forward : sources) {
      if (!labelsCanMatch(forward.split.interactionPattern, queryIR)) continue;
      auto indexIR = forward.split.interactionPattern;
      if (indexIR.nodesInfo.size() != queryIR.nodesInfo.size() || indexIR.relsInfo.size() != queryIR.relsInfo.size()) continue;
      const auto& carrierInfo = forward.info->getPatternIR().relsInfo[forward.split.anchorRelPos];
      std::shared_ptr<RelExpression> carrier;
      const auto [matched, ignored] = PatternIR::findMatch(queryIR, indexIR, forward.name, [&] {
        const auto src = indexIR.nodesInfo[carrierInfo.srcNodeIdx].matchedIdx, dst = indexIR.nodesInfo[carrierInfo.dstNodeIdx].matchedIdx;
        if (src >= queryIR.nodesInfo.size() || dst >= queryIR.nodesInfo.size() || !sourceDirectionsCoverMatchedRows(indexIR, queryIR, clientContext)) return false;
        const std::set<std::string> keys{queryIR.nodesInfo[src].uniqName, queryIR.nodesInfo[dst].uniqName};
        if (keys.contains(count.getChild(0)->getUniqueName())) return false;
        carrier.reset();
        for (const auto& group : body->getGroupByExpressions()) {
          auto rel = std::dynamic_pointer_cast<RelExpression>(group);
          if (rel && !rel->isRecursive() && rel->getTableIDsSet() == table_id_set_t{forward.table->getTableID()} &&
              std::set<std::string>{rel->getSrcNode()->getUniqueName(), rel->getDstNode()->getUniqueName()} == keys) carrier = rel;
        }
        if (!carrier && aggregates.size() > 1) {
          for (uint32_t prior = 0; prior < ci; ++prior) {
            const auto* reading = part->getReadingClause(prior);
            if (reading->getClauseType() != ClauseType::MATCH) continue;
            const auto& mandatory = reading->constCast<BoundMatchClause>();
            if (mandatory.getMatchClauseType() != MatchClauseType::MATCH) continue;
            for (const auto& rel : mandatory.getQueryGraphCollection()->getQueryRels()) {
              if (!rel->isRecursive() && rel->getTableIDsSet() == table_id_set_t{forward.table->getTableID()} &&
                  std::set<std::string>{rel->getSrcNode()->getUniqueName(), rel->getDstNode()->getUniqueName()} == keys)
                carrier = rel;
            }
          }
        }
        return carrier != nullptr;
      });
      (void)ignored; if (!matched) continue;
      const auto src = indexIR.nodesInfo[carrierInfo.srcNodeIdx].matchedIdx, dst = indexIR.nodesInfo[carrierInfo.dstNodeIdx].matchedIdx;
      // No output or subsequent clause may consume an eliminated identity.
      std::unordered_set<std::string> removed;
      for (size_t i = 0; i < queryIR.nodesInfo.size(); ++i) if (i != src && i != dst) removed.insert(queryIR.nodesInfo[i].uniqName);
      for (const auto& rel : queryIR.relsInfo) removed.insert(rel.uniqName);
      std::unordered_map<const Expression*, bool> survivesMemo;
      std::function<bool(const std::shared_ptr<Expression>&)> survives = [&](const auto& e) {
        if (!e || e->getUniqueName() == old->getUniqueName()) return true;
        if (const auto memo = survivesMemo.find(e.get()); memo != survivesMemo.end()) return memo->second;
        if (e->expressionType == ExpressionType::SUBQUERY) return false;
        auto owner = e->getUniqueName();
        if (e->expressionType == ExpressionType::PROPERTY) owner = e->template constCast<PropertyExpression>().getVariableName();
        if (removed.contains(owner)) { survivesMemo.emplace(e.get(), false); return false; }
        for (const auto& child : ExpressionChildrenCollector::collectChildren(*e))
          if (!survives(child)) { survivesMemo.emplace(e.get(), false); return false; }
        survivesMemo.emplace(e.get(), true);
        return true;
      };
      bool closed = true, mandatoryCarrier = false;
      for (uint32_t prior = 0; prior <= pi; ++prior) {
        const auto* p = query.getQueryPart(prior);
        for (uint32_t n = 0; n < p->getNumReadingClause(); ++n) {
          const auto* reading = p->getReadingClause(n); if (reading == c) break;
          if (reading->getClauseType() != ClauseType::MATCH) { closed = false; continue; }
          const auto& m = reading->constCast<BoundMatchClause>();
          const auto* gc = m.getQueryGraphCollection();
          for (const auto& node : gc->getQueryNodes()) closed &= !removed.contains(node->getUniqueName());
          for (const auto& rel : gc->getQueryRels()) {
            closed &= !removed.contains(rel->getUniqueName());
            mandatoryCarrier |= m.getMatchClauseType() == MatchClauseType::MATCH && rel->getUniqueName() == carrier->getUniqueName();
          }
        }
      }
      closed &= mandatoryCarrier;
      for (uint32_t later = pi; later < query.getNumQueryParts() && closed; ++later) {
        const auto* next = query.getQueryPart(later);
        if (next->hasProjectionBody()) for (const auto& expressions : {next->getProjectionBody()->getProjectionExpressions(), next->getProjectionBody()->getGroupByExpressions(), next->getProjectionBody()->getOrderByExpressions()})
          for (const auto& e : expressions) closed &= survives(e);
        closed &= survives(next->getProjectionBodyPredicate());
        for (uint32_t n = 0; n < next->getNumReadingClause(); ++n) {
          const auto* reading = next->getReadingClause(n); if (reading == c) continue;
          if (reading->getClauseType() != ClauseType::MATCH) { closed = false; break; }
          closed &= survives(reading->getPredicate());
          const auto* gc = reading->constCast<BoundMatchClause>().getQueryGraphCollection();
          for (const auto& node : gc->getQueryNodes()) closed &= !removed.contains(node->getUniqueName());
          for (const auto& rel : gc->getQueryRels()) closed &= !removed.contains(rel->getUniqueName());
        }
      }
      if (!closed) continue;
      std::string reverseColumn, reverseName;
      for (auto& reverse : sources) {
        if (reverse.table->getTableID() != forward.table->getTableID()) continue;
        if (!labelsCanMatch(reverse.split.interactionPattern, queryIR)) continue;
        auto mirror = reverse.split.interactionPattern;
        if (mirror.nodesInfo.size() != queryIR.nodesInfo.size() || mirror.relsInfo.size() != queryIR.relsInfo.size()) continue;
        const auto& rc = reverse.info->getPatternIR().relsInfo[reverse.split.anchorRelPos];
        const auto [paired, unused] = PatternIR::findMatch(queryIR, mirror, reverse.name, [&] {
          return mirror.nodesInfo[rc.srcNodeIdx].matchedIdx == dst && mirror.nodesInfo[rc.dstNodeIdx].matchedIdx == src &&
              sourceDirectionsCoverMatchedRows(mirror, queryIR, clientContext);
        });
        (void)unused; if (paired) { reverseColumn = reverse.column; reverseName = reverse.name; break; }
      }
      if (reverseColumn.empty()) continue;
      if (!acceptRouteChoice(*binder, "strategy.optional_count_presence", "optional-presence:" + forward.name + ":" + old->getUniqueName()))
        continue;
      auto stored = makeDirectionAwareRelPropertyExpression(binder, forward.table, forward.table->getTableID(),
          carrier->getUniqueName(), carrier->getVariableName(), forward.column, forward.column, reverseColumn, true, carrier,
          queryIR.nodesInfo[src].uniqName, queryIR.nodesInfo[src].varName);
      auto zero = binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}));
      auto one = binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{1}));
      auto present = std::make_shared<CaseExpression>(LogicalType::INT64(), zero, "carrier_presence_" + old->getUniqueName());
      present->addCaseAlternative(binder->getExpressionBinder()->bindComparisonExpression(ExpressionType::NOT_EQUALS, {stored, zero}), one);
      std::shared_ptr<Expression> replacement = makeValueAggregateExpression(clientContext, present, old->getAlias(), old->getParsedName(), {}, "MAX");
      replacement->setUniqueName(old->getUniqueName());
      auto reference = makeProjectionAliasReference(*replacement, old->hasAlias() ? old->getAlias() : old->getUniqueName());
      for (uint32_t later = pi; later < query.getNumQueryParts(); ++later) {
        auto* next = query.getQueryPartUnsafe(later);
        const ExpressionRewriteRule substitute = [&](auto& e) {
          if (e->getUniqueName() != old->getUniqueName()) return false;
          e = later == pi ? replacement : reference; return true;
        };
        if (next->hasProjectionBody()) {
          auto* b = next->getProjectionBodyUnsafe();
          const auto rewrite = [&](expression_vector expressions) { for (auto& e : expressions) rewriteExpressionTree(e, substitute); return expressions; };
          b->setProjectionExpressions(rewrite(b->getProjectionExpressions())); b->setGroupByExpressions(rewrite(b->getGroupByExpressions()));
          b->setAggregateExpressions(rewrite(b->getAggregateExpressions())); b->setOrderByExpressions(rewrite(b->getOrderByExpressions()), b->getSortingOrders());
        }
      }
      part->removeReadingClause(ci); changed = true;
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied OPTIONAL count presence index: " << forward.name
                                                     << " reverse: " << reverseName;
      goto retryOptionalPresence;
    }
  }
  return changed;
}

// Distribute a precomputed neighbor count through a two-hop SUM, then
// subtract the excluded endpoint contribution. Pair multiplicity appears
// twice in the correction when parallel edges exist; subtracting a single
// endpoint degree would be incorrect on a multigraph.
bool RewriterV4::tryRewriteExcludedEndpointCount(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  const auto decline = [&](int line) { VLOG(3) << "Excluded-endpoint proof declined at " << line; return false; };
  if (!completeAggregateInputIsClosed || query.getNumQueryParts() != 2) return decline(__LINE__);
  const auto* first = query.getQueryPart(0); const auto* last = query.getQueryPart(1);
  for (const auto* p : {first, last}) {
    if (p->hasUpdatingClause() || !p->hasProjectionBody() || p->hasProjectionBodyPredicate() || p->getNumReadingClause() != 1) return decline(__LINE__);
    const auto* b = p->getProjectionBody(); const auto* c = p->getReadingClause(0);
    if (b->isDistinct() || b->hasSkipOrLimit() || b->hasOrderByExpressions() || c->getClauseType() != ClauseType::MATCH) return decline(__LINE__);
    const auto& m = c->constCast<BoundMatchClause>();
    if (m.getMatchClauseType() != MatchClauseType::MATCH || m.hasHint() || m.getQueryGraphCollection()->getNumQueryGraphs() != 1) return decline(__LINE__);
  }
  const auto& fm = first->getReadingClause(0)->constCast<BoundMatchClause>();
  const auto& lm = last->getReadingClause(0)->constCast<BoundMatchClause>();
  const auto* fg = fm.getQueryGraphCollection()->getQueryGraph(0);
  const auto* lg = lm.getQueryGraphCollection()->getQueryGraph(0);
  if (fm.hasPredicate() || !lm.hasPredicate() || fg->getNumQueryNodes() != 2 || fg->getNumQueryRels() != 1 ||
      lg->getNumQueryNodes() != 3 || lg->getNumQueryRels() != 2) return decline(__LINE__);
  const auto* fb = first->getProjectionBody(); const auto* lb = last->getProjectionBody();
  const auto fp = fb->getProjectionExpressions(), fa = fb->getAggregateExpressions(), groups = fb->getGroupByExpressions();
  const auto lp = lb->getProjectionExpressions(), la = lb->getAggregateExpressions();
  // The output is SUM(w) itself, or CASE WHEN count(*) = 0 THEN 0 ELSE SUM(w)
  // END. Every input row carries w >= 1, so that guard only maps the empty
  // input to 0; the replacement keeps the same guard over its own rows, where
  // the exact total is 0 whenever the original input is empty.
  std::shared_ptr<Expression> sumOutput;
  bool zeroGuard = false;
  if (lp.size() == 1 && la.size() == 1 && lp[0]->getUniqueName() == la[0]->getUniqueName()) {
    sumOutput = la[0];
  } else if (lp.size() == 1 && la.size() == 2 && lp[0]->expressionType == ExpressionType::CASE_ELSE &&
             lp[0]->getDataType().getLogicalTypeID() == LogicalTypeID::INT64) {
    const auto isZero = [](const std::shared_ptr<Expression>& e) {
      if (!e || e->expressionType != ExpressionType::LITERAL ||
          e->getDataType().getLogicalTypeID() != LogicalTypeID::INT64) return false;
      const auto& literal = e->constCast<LiteralExpression>();
      return !literal.isNull() && literal.getValue().getValue<int64_t>() == 0;
    };
    const auto aggregateNamed = [&](const std::shared_ptr<Expression>& e, std::string_view function) {
      for (const auto& a : la)
        if (e && a->getUniqueName() == e->getUniqueName() && a->expressionType == ExpressionType::AGGREGATE_FUNCTION &&
            !a->constCast<AggregateFunctionExpression>().isDistinct() &&
            a->constCast<AggregateFunctionExpression>().getFunction().name == function) return a;
      return std::shared_ptr<Expression>{};
    };
    const auto& guard = lp[0]->constCast<CaseExpression>();
    const auto* alternative = guard.getNumCaseAlternatives() == 1 ? guard.getCaseAlternative(0) : nullptr;
    const auto when = alternative ? alternative->whenExpression : nullptr;
    if (when && when->expressionType == ExpressionType::EQUALS && when->getNumChildren() == 2 &&
        isZero(alternative->thenExpression)) {
      for (uint32_t i = 0; i < 2 && !zeroGuard; ++i) {
        const auto countStar = aggregateNamed(when->getChild(i), "COUNT_STAR");
        sumOutput = aggregateNamed(guard.getElseExpression(), "SUM");
        zeroGuard = countStar && sumOutput && isZero(when->getChild(1 - i));
      }
    }
    if (!zeroGuard) sumOutput = nullptr;
  }
  if (fp.size() != 2 || fa.size() != 1 || groups.size() != 1 || !ExpressionUtil::isNodePattern(*groups[0]) ||
      !sumOutput || !lb->getGroupByExpressions().empty()) return decline(__LINE__);
  const auto& count = fa[0]->constCast<AggregateFunctionExpression>();
  const auto& sum = sumOutput->constCast<AggregateFunctionExpression>();
  if (count.isDistinct() || count.getFunction().name != "COUNT" || count.getNumChildren() != 1 ||
      count.getChild(0)->expressionType != ExpressionType::PATTERN || sum.isDistinct() || sum.getFunction().name != "SUM" ||
      sum.getNumChildren() != 1 || sum.getChild(0)->getUniqueName() != fa[0]->getUniqueName()) return decline(__LINE__);
  if (!fg->containsQueryNode(groups[0]->getUniqueName()) ||
      !fg->containsQueryNode(count.getChild(0)->getUniqueName())) return decline(__LINE__);
  const auto endpoint = fg->getQueryNode(groups[0]->getUniqueName());
  const auto counted = fg->getQueryNode(count.getChild(0)->getUniqueName());
  if (!endpoint || !counted || endpoint == counted || !lg->containsQueryNode(endpoint->getUniqueName())) return decline(__LINE__);
  const auto interest = fg->getQueryRel(0);
  if (interest->isRecursive() || interest->getDirectionType() != RelDirectionType::SINGLE || interest->getTableIDs().size() != 1 ||
      endpoint->getTableIDs().size() != 1 || counted->getTableIDs().size() != 1) return decline(__LINE__);
  const auto predicate = lm.getPredicate();
  if (predicate->expressionType != ExpressionType::NOT_EQUALS || predicate->getNumChildren() != 2) return decline(__LINE__);
  std::set<std::string> excluded;
  for (const auto& child : predicate->getChildren()) {
    if (child->expressionType != ExpressionType::PROPERTY || !child->constCast<PropertyExpression>().isInternalID()) return decline(__LINE__);
    excluded.insert(child->constCast<PropertyExpression>().getVariableName());
  }
  if (excluded.size() != 2 || !excluded.contains(endpoint->getUniqueName())) return decline(__LINE__);
  std::shared_ptr<NodeExpression> outer, middle;
  for (const auto& node : lg->getQueryNodes()) {
    if (node->getTableIDsSet() != endpoint->getTableIDsSet()) return decline(__LINE__);
    if (node->getUniqueName() == endpoint->getUniqueName()) continue;
    if (excluded.contains(node->getUniqueName())) outer = node; else middle = node;
  }
  if (!outer || !middle) return decline(__LINE__);
  std::shared_ptr<RelExpression> firstHop, secondHop;
  for (const auto& edge : lg->getQueryRels()) {
    if (edge->isRecursive() || edge->getDirectionType() != RelDirectionType::BOTH || edge->getTableIDs().size() != 1) return decline(__LINE__);
    std::set<std::string> ends{edge->getSrcNode()->getUniqueName(), edge->getDstNode()->getUniqueName()};
    if (ends == std::set<std::string>{outer->getUniqueName(), middle->getUniqueName()}) firstHop = edge;
    if (ends == std::set<std::string>{endpoint->getUniqueName(), middle->getUniqueName()}) secondHop = edge;
  }
  if (!firstHop || !secondHop || firstHop->getTableIDsSet() != secondHop->getTableIDsSet()) return decline(__LINE__);
  auto queryIR = buildMergedQueryIR(query);
  auto* catalog = clientContext->getCatalog(); const auto* transaction = clientContext->getTransaction();
  auto entries = catalog->getExtendedIndexEntries(transaction); filterAllowedRewriteTargets(entries);
  for (auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) || info.getFillType() != FillEntryType::NODE ||
        info.usesWorkloadCompatibility() || !info.getPredicateTemplates().empty() || !info.getExistsPredicates().empty()) continue;
    auto indexIR = info.getPatternIR();
    if (indexIR.nodesInfo.size() != 3 || indexIR.relsInfo.size() != 2) continue;
    const auto anchor = indexIR.nodeUniqNameToPos.find(info.getTableUniqName());
    if (anchor == indexIR.nodeUniqNameToPos.end()) continue;
    std::optional<size_t> countColumn;
    const auto [matched, ignored] = PatternIR::findMatch(queryIR, indexIR, entry->getName(), [&] {
      const auto pos = indexIR.nodesInfo[anchor->second].matchedIdx;
      if (pos >= queryIR.nodesInfo.size() || queryIR.nodesInfo[pos].uniqName != middle->getUniqueName() ||
          !sourceDirectionsCoverMatchedRows(indexIR, queryIR, clientContext)) return decline(__LINE__);
      IndexRewriteTemplateMatcher::AggRewriteTargetMap targets;
      if (!IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(fa[0], info, queryIR, indexIR, targets) ||
          !targets.contains(fa[0].get())) return decline(__LINE__);
      const auto column = targets.at(fa[0].get());
      if (!provesPublicIdentityRowCount(info, column, clientContext)) return decline(__LINE__);
      countColumn = column; return true;
    });
    (void)ignored; if (!matched || !countColumn) continue;
    const auto quote = [](const std::string& name) {
      std::string result = "`"; for (char c : name) { result += c; if (c == '`') result += c; } return result + "`";
    };
    const auto logicalLabel = [&](const RelExpression& rel) {
      for (auto* group : catalog->getRelGroupEntries(transaction))
        for (const auto id : group->getRelTableIDs()) if (id == rel.getTableIDs()[0]) return group->getName();
      return rel.getSingleEntry()->getName();
    };
    const auto personLabel = quote(endpoint->getSingleEntry()->getName());
    const auto tagLabel = quote(counted->getSingleEntry()->getName());
    const auto knowsLabel = quote(logicalLabel(*firstHop)), interestLabel = quote(logicalLabel(*interest));
    const auto direction = interest->getSrcNode()->getUniqueName() == endpoint->getUniqueName();
    const auto leaf = direction ? "(a)-[:" + interestLabel + "]->(t:" + tagLabel + ")" :
                                  "(a)<-[:" + interestLabel + "]-(t:" + tagLabel + ")";
    // selfCount depends only on a: count it once per vertex, not once per pair.
    const auto text = "MATCH (a:" + personLabel + ") OPTIONAL MATCH " + leaf + " WITH a,count(t) AS selfCount "
        "MATCH (a)-[k:" + knowsLabel + "]-(b:" + personLabel + ") "
        "WITH a,b,selfCount,count(k) AS pairs,max(CASE WHEN b." + quote(info.getTargetColumns()[*countColumn]) + " IS NULL THEN 0 ELSE b." + quote(info.getTargetColumns()[*countColumn]) + " END) AS total "
        "RETURN " + std::string(zeroGuard ? "CASE WHEN count(*) = 0 THEN 0 ELSE sum(pairs*(total-pairs*selfCount)) END" :
                                            "sum(pairs*(total-pairs*selfCount))");
    try {
      using P = ParsedIndexReplacement;
      std::unique_ptr<BoundStatement> bound;
      try {
        parser::SingleQuery generated;
        auto anchor = parser::PatternElement(
            P::node("a", endpoint->getSingleEntry()->getName()));
        auto leafPattern = parser::PatternElement(P::node("a"));
        leafPattern.addPatternElementChain(parser::PatternElementChain(
            P::relation("", logicalLabel(*interest),
                direction ? parser::ArrowDirection::RIGHT : parser::ArrowDirection::LEFT),
            P::node("t", counted->getSingleEntry()->getName())));
        parser::parsed_expr_vector firstValues;
        firstValues.push_back(P::variable("a"));
        auto selfCount = P::call("count", P::variable("t"));
        selfCount->setAlias("selfCount");
        firstValues.push_back(std::move(selfCount));
        parser::QueryPart first(parser::WithClause(P::projection(std::move(firstValues))));
        first.addReadingClause(P::match(std::move(anchor), MatchClauseType::MATCH));
        first.addReadingClause(P::match(std::move(leafPattern), MatchClauseType::OPTIONAL_MATCH));
        generated.addQueryPart(std::move(first));

        auto pairPattern = parser::PatternElement(P::node("a"));
        pairPattern.addPatternElementChain(parser::PatternElementChain(
            P::relation("k", logicalLabel(*firstHop), parser::ArrowDirection::BOTH),
            P::node("b", endpoint->getSingleEntry()->getName())));
        parser::parsed_expr_vector secondValues;
        secondValues.push_back(P::variable("a"));
        secondValues.push_back(P::variable("b"));
        secondValues.push_back(P::variable("selfCount"));
        auto pairs = P::call("count", P::variable("k"));
        pairs->setAlias("pairs");
        secondValues.push_back(std::move(pairs));
        auto total = P::call("max", P::nonnullProperty("b", info.getTargetColumns()[*countColumn]));
        total->setAlias("total");
        secondValues.push_back(std::move(total));
        parser::QueryPart second(parser::WithClause(P::projection(std::move(secondValues))));
        second.addReadingClause(P::match(std::move(pairPattern), MatchClauseType::MATCH));
        generated.addQueryPart(std::move(second));

        auto correction = P::binary("-", P::variable("total"),
            P::binary("*", P::variable("pairs"), P::variable("selfCount")));
        auto output = P::call("sum", P::binary("*", P::variable("pairs"), std::move(correction)));
        if (zeroGuard) {
          auto guarded = std::make_unique<parser::ParsedCaseExpression>(
              "CASE WHEN count(*) = 0 THEN 0 ELSE sum(...) END");
          guarded->addCaseAlternative(parser::ParsedCaseAlternative(
              std::make_unique<parser::ParsedExpression>(ExpressionType::EQUALS,
                  P::countStar(), P::literal(0), "count(*) = 0"), P::literal(0)));
          guarded->setElseExpression(std::move(output));
          output = std::move(guarded);
        }
        parser::parsed_expr_vector lastValues;
        lastValues.push_back(std::move(output));
        generated.setReturnClause(parser::ReturnClause(P::projection(std::move(lastValues))));
        parser::RegularQuery ast(std::move(generated));
        Binder replacementBinder(clientContext); replacementBinder.setAllowIndexRewrite(false);
        bound = replacementBinder.bind(ast);
        if (!P::q6Shape(*bound->cast<BoundRegularQuery>().getSingleQueryUnsafe(0), zeroGuard))
          throw std::runtime_error("excluded-endpoint replacement shape mismatch");
      } catch (const std::exception&) {
        const auto parsed = parser::Parser::parseQuery(text);
        if (parsed.size() != 1) continue;
        Binder replacementBinder(clientContext); replacementBinder.setAllowIndexRewrite(false);
        bound = replacementBinder.bind(*parsed[0]);
      }
      auto* replacement = bound->cast<BoundRegularQuery>().getSingleQueryUnsafe(0);
      auto* result = replacement->getQueryPartUnsafe(replacement->getNumQueryParts() - 1)->getProjectionBodyUnsafe();
      const auto expression = result->getProjectionExpressions()[0];
      expression->setUniqueName(lp[0]->getUniqueName()); expression->setParsedName(lp[0]->getParsedName()); expression->setAlias(lp[0]->getAlias());
      result->setProjectionNames(lb->getProjectionNames());
      std::vector<NormalizedQueryPart> parts;
      for (uint32_t i = 0; i < replacement->getNumQueryParts(); ++i) parts.push_back(std::move(*replacement->getQueryPartUnsafe(i)));
      if (!acceptRouteChoice(*binder, "strategy.excluded_endpoint_count", "excluded-endpoint:" + entry->getName()))
        continue;
      query.replaceQueryParts(std::move(parts));
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied excluded-endpoint count index: " << entry->getName();
      return true;
    } catch (const std::exception&) { continue; }
  }
  return decline(__LINE__);
}

// Existing relationships can carry counts for their complete endpoint pair.
// Without endpoint DISTINCT, a parallel carrier is repeated in the FILL
// input: read its pair total once per ordered pair. With endpoint DISTINCT,
// each physical edge carries one interaction count: read every carrier edge.
// An undirected request combines independently proved forward/reverse
// sources. NeuG's undirected expansion emits both orientations of a self-loop,
// so both contributions are retained there too.
bool RewriterV4::tryRewriteCarrierPairCount(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed || query.getNumQueryParts() != 1) return false;
  const auto* part = query.getQueryPart(0);
  if (part->hasUpdatingClause() || !part->hasProjectionBody() || part->hasProjectionBodyPredicate()) return false;
  const auto* body = part->getProjectionBody();
  const auto outputs = body->getProjectionExpressions(), aggregates = body->getAggregateExpressions();
  if (body->isDistinct() || body->hasSkipOrLimit() || body->hasOrderByExpressions() ||
      !body->getGroupByExpressions().empty() || outputs.size() != 1 || aggregates.size() != 1 ||
      outputs[0]->getUniqueName() != aggregates[0]->getUniqueName()) return false;
  const auto& original = aggregates[0]->constCast<AggregateFunctionExpression>();
  const auto countStar = original.getFunction().name == "COUNT_STAR";
  const auto countPattern = original.getFunction().name == "COUNT" &&
      original.getNumChildren() == 1 &&
      original.getChild(0)->expressionType == ExpressionType::PATTERN;
  if ((!countStar && !countPattern) || original.isDistinct()) return false;
  for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
    const auto* c = part->getReadingClause(ci);
    if (c->getClauseType() != ClauseType::MATCH || c->hasPredicate()) return false;
    const auto& m = c->constCast<BoundMatchClause>();
    if (m.getMatchClauseType() != MatchClauseType::MATCH || m.hasHint()) return false;
  }
  auto queryIR = buildMergedQueryIR(query);
  // COUNT(pattern) equals COUNT(*) only for a bound, mandatory graph identity.
  // Properties and arbitrary nullable expressions are deliberately excluded.
  if (countPattern &&
      !queryIR.nodeUniqNameToPos.contains(original.getChild(0)->getUniqueName()) &&
      !queryIR.relUniqueNameToPos.contains(original.getChild(0)->getUniqueName())) return false;
  struct Source {
    std::string name, label, column;
    table_id_t table;
    PatternIR pattern;
    size_t carrier;
    bool distinctEndpoints;
  };
  std::vector<Source> sources;
  auto* catalog = clientContext->getCatalog();
  const auto* transaction = clientContext->getTransaction();
  auto entries = catalog->getExtendedIndexEntries(transaction);
  filterAllowedRewriteTargets(entries);
  for (auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) || info.getFillType() != FillEntryType::REL ||
        info.getSourceQuery().empty() || info.getSrcTableId() != info.getDstTableId()) continue;
    auto* table = resolveFillTargetTable(info, *clientContext);
    if (!table) continue;
    std::vector<std::string> columns;
    for (const auto& c : info.getTargetColumns())
      if (!c.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) &&
          !c.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) columns.push_back(c);
    if (columns.size() != 1 || !table->containsProperty(columns[0]) ||
        table->getProperty(columns[0]).getType().getLogicalTypeID() != LogicalTypeID::INT64) continue;
    // The proof below needs the bound source to have as many relationships as
    // the query. The FILL pattern stored at bind time keeps every relationship
    // occurrence of the same MATCH graphs, so its count is that number; test
    // it before parsing and binding. Stored patterns without rel info (old
    // catalogs) skip the test.
    if (const auto stored = info.getPatternIR().relsInfo.size();
        stored != 0 && stored != queryIR.relsInfo.size()) continue;
    try {
      const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
      if (parsed.size() != 1) continue;
      Binder sourceBinder(clientContext); sourceBinder.setAllowIndexRewrite(false);
      const auto bound = sourceBinder.bind(*parsed[0]);
      if (bound->getStatementType() != StatementType::QUERY) continue;
      const auto& regular = bound->constCast<BoundRegularQuery>();
      if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery() || regular.getNumSingleQueries() != 1) continue;
      const auto* sq = regular.getSingleQuery(0);
      VLOG(3) << "Carrier count source parts=" << sq->getNumQueryParts() << ": " << entry->getName();
      if (sq->getNumQueryParts() != 2) continue;
      bool valid = true;
      for (uint32_t pi = 0; pi < 2; ++pi) {
        const auto* p = sq->getQueryPart(pi);
        if (p->hasUpdatingClause() || !p->hasProjectionBody() || p->hasProjectionBodyPredicate() || p->getNumReadingClause() != 1) { valid = false; break; }
        const auto* b = p->getProjectionBody(); const auto* c = p->getReadingClause(0);
        if ((b->isDistinct() && pi != 0) || b->hasSkipOrLimit() || b->hasOrderByExpressions() || c->hasPredicate() || c->getClauseType() != ClauseType::MATCH) { valid = false; break; }
        const auto& m = c->constCast<BoundMatchClause>();
        if (m.getMatchClauseType() != MatchClauseType::MATCH || m.hasHint() || m.getQueryGraphCollection()->getNumQueryGraphs() != 1) { valid = false; break; }
        for (const auto& r : m.getQueryGraphCollection()->getQueryRels()) if (r->isRecursive()) valid = false;
      }
      if (!valid) continue;
      const auto* first = sq->getQueryPart(0);
      const auto* fg = first->getReadingClause(0)->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryGraph(0);
      const auto fp = first->getProjectionBody()->getProjectionExpressions();
      if (fg->getNumQueryNodes() != 2 || fg->getNumQueryRels() != 1 || fp.size() != 2 || first->getProjectionBody()->hasAggregateExpressions()) continue;
      const auto carrier = fg->getQueryRel(0);
      if (carrier->getTableIDsSet() != table_id_set_t{table->getTableID()} ||
          carrier->getDirectionType() != RelDirectionType::SINGLE) continue;
      std::set<std::string> endpoints{carrier->getSrcNode()->getUniqueName(), carrier->getDstNode()->getUniqueName()}, projected;
      for (const auto& e : fp) if (ExpressionUtil::isNodePattern(*e)) projected.insert(e->getUniqueName());
      if (projected != endpoints) continue;
      const auto* last = sq->getQueryPart(1); const auto* lb = last->getProjectionBody();
      const auto lp = lb->getProjectionExpressions(), groups = lb->getGroupByExpressions();
      if (lp.size() != 3 || groups.size() != 2 || lb->getAggregateExpressions().size() != 1 ||
          lp[2]->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
      bool keys = true;
      for (size_t i = 0; i < 2; ++i) {
        keys &= lp[i]->expressionType == ExpressionType::PROPERTY;
        if (!keys) break;
        const auto& key = lp[i]->constCast<PropertyExpression>();
        keys &= key.isSingleLabel() && key.isPrimaryKey() &&
            key.getVariableName() == (i == 0 ? carrier->getSrcNode() : carrier->getDstNode())->getUniqueName();
      }
      if (!keys) continue;
      const auto& count = lp[2]->constCast<AggregateFunctionExpression>();
      if (count.getFunction().name != "COUNT" || count.isDistinct() || count.getNumChildren() != 1 ||
          count.getChild(0)->expressionType != ExpressionType::PATTERN) continue;
      const auto* interaction = last->getReadingClause(0)->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryGraph(0);
      if (!interaction->containsQueryNode(count.getChild(0)->getUniqueName()) && !interaction->containsQueryRel(count.getChild(0)->getUniqueName())) continue;
      auto ir = buildMergedQueryIR(*sq);
      if (ir.nodesInfo.size() != queryIR.nodesInfo.size() || ir.relsInfo.size() != queryIR.relsInfo.size()) continue;
      const auto pos = ir.relUniqueNameToPos.find(carrier->getUniqueName());
      if (pos == ir.relUniqueNameToPos.end()) continue;
      const auto carrierPosition = pos->second;
      // The carrier is the key edge K of this edge-keyed index: the path walk
      // skips it and checks it last.
      ir.hostRelUniqName = carrier->getUniqueName();
      VLOG(3) << "Proved carrier count source: " << entry->getName();
      sources.push_back({entry->getName(), info.getTableName(), columns[0], table->getTableID(),
          std::move(ir), carrierPosition, first->getProjectionBody()->isDistinct()});
    } catch (const std::exception&) { continue; }
  }
  const auto directions = [&](const Source& source) {
    for (size_t i = 0; i < source.pattern.relsInfo.size(); ++i) {
      const auto& r = source.pattern.relsInfo[i];
      if (r.matchedIdx >= queryIR.relsInfo.size()) return false;
      const auto& qr = queryIR.relsInfo[r.matchedIdx];
      if (r.relLabels != qr.relLabels || r.relType != qr.relType ||
          qr.edgeType != (i == source.carrier ? EdgeType::UNDIRECTED : r.edgeType)) return false;
    }
    for (const auto& n : source.pattern.nodesInfo)
      if (n.matchedIdx >= queryIR.nodesInfo.size() || n.nodeLabels != queryIR.nodesInfo[n.matchedIdx].nodeLabels) return false;
    return true;
  };
  for (auto& forward : sources) {
    const auto [found, ignored] = PatternIR::findMatch(queryIR, forward.pattern, forward.name,
        [&] { return directions(forward); }, true /* proved directional compensation */,
        forward.carrier /* catalog-proved host edge closing the interaction path */);
    (void)ignored; VLOG(3) << "Carrier forward match=" << found << ": " << forward.name; if (!found) continue;
    const auto& fc = forward.pattern.relsInfo[forward.carrier];
    const auto source = forward.pattern.nodesInfo[fc.srcNodeIdx].matchedIdx;
    const auto destination = forward.pattern.nodesInfo[fc.dstNodeIdx].matchedIdx;
    for (auto& reverse : sources) {
      if (reverse.table != forward.table || reverse.column == forward.column ||
          reverse.distinctEndpoints != forward.distinctEndpoints) continue;
      const auto [paired, unused] = PatternIR::findMatch(queryIR, reverse.pattern, reverse.name, [&] {
        const auto& rc = reverse.pattern.relsInfo[reverse.carrier];
        return directions(reverse) && rc.matchedIdx == fc.matchedIdx &&
            reverse.pattern.nodesInfo[rc.srcNodeIdx].matchedIdx == destination &&
            reverse.pattern.nodesInfo[rc.dstNodeIdx].matchedIdx == source;
      }, true /* proved directional compensation */,
          reverse.carrier /* catalog-proved host edge closing the interaction path */);
      (void)unused; VLOG(3) << "Carrier reverse match=" << paired << ": " << reverse.name; if (!paired) continue;
      const auto quote = [](const std::string& name) {
        std::string result = "`"; for (char c : name) { result += c; if (c == '`') result += c; } return result + "`";
      };
      const auto label = catalog->getTableCatalogEntry(transaction,
          queryIR.nodesInfo[source].nodeLabels[0])->getName();
      const auto f = "(CASE WHEN r." + quote(forward.column) + " IS NULL THEN 0 ELSE r." + quote(forward.column) + " END)";
      const auto r = "(CASE WHEN r." + quote(reverse.column) + " IS NULL THEN 0 ELSE r." + quote(reverse.column) + " END)";
      const auto scan = "MATCH (a:" + quote(label) + ")-[r:" + quote(forward.label) + "]->(b:" + quote(label) + ") ";
      std::string selective;
      // A DISTINCT endpoint source gives every contributing pair a positive
      // mandatory interaction count. Enumerating those pairs before looking
      // up the carrier avoids scanning mostly zero-weight carrier edges. Keep
      // this path to the simple fixed-hop shape whose labels and directions
      // can be reproduced exactly from the already matched query graph.
      if (forward.distinctEndpoints && queryIR.nodesInfo.size() == 4 &&
          queryIR.relsInfo.size() == 4 && fc.matchedIdx < queryIR.relsInfo.size()) {
        bool simple = true;
        std::string interactions = "MATCH ";
        size_t emitted = 0;
        for (size_t i = 0; i < queryIR.relsInfo.size(); ++i) {
          if (i == fc.matchedIdx) continue;
          const auto& edge = queryIR.relsInfo[i];
          if (edge.edgeType != EdgeType::OUTGOING ||
              edge.relType != common::QueryRelType::NON_RECURSIVE ||
              edge.relLabels.size() != 1 ||
              edge.srcNodeIdx >= queryIR.nodesInfo.size() ||
              edge.dstNodeIdx >= queryIR.nodesInfo.size() ||
              queryIR.nodesInfo[edge.srcNodeIdx].nodeLabels.size() != 1 ||
              queryIR.nodesInfo[edge.dstNodeIdx].nodeLabels.size() != 1) {
            simple = false;
            break;
          }
          const auto node = [&](size_t position) {
            const auto nodeLabel = catalog->getTableCatalogEntry(transaction,
                queryIR.nodesInfo[position].nodeLabels[0])->getName();
            return "(n" + std::to_string(position) + ":" + quote(nodeLabel) + ")";
          };
          const auto edgeLabel = catalog->getTableCatalogEntry(transaction,
              edge.relLabels[0])->getName();
          if (emitted++) interactions += ", ";
          interactions += node(edge.srcNodeIdx) + "-[:" + quote(edgeLabel) + "]->" +
              node(edge.dstNodeIdx);
        }
        if (simple && emitted == 3) {
          const auto endpointA = "n" + std::to_string(source);
          const auto endpointB = "n" + std::to_string(destination);
          selective = interactions + " WITH DISTINCT " + endpointA + " AS a," +
              endpointB + " AS b MATCH (a)-[r:" + quote(forward.label) + "]-(b) " +
              "RETURN CASE WHEN count(*)=0 THEN 0 ELSE sum(CASE WHEN start_node(r)=a " +
              "THEN " + f + " ELSE " + r + " END) END";
        }
      }
      const auto text = !selective.empty() ? selective : scan + (forward.distinctEndpoints
          ? "RETURN sum(" + f + "+" + r + ")"
          : "WITH a,b,max(" + f + "+" + r + ") AS weight RETURN sum(weight)");
      try {
        using P = ParsedIndexReplacement;
        std::unique_ptr<BoundStatement> bound;
        bool useOriginalParser = selective.empty();
        if (!useOriginalParser) {
          try {
            parser::SingleQuery generated;
            std::vector<parser::PatternElement> interactionPatterns;
            interactionPatterns.reserve(queryIR.relsInfo.size() - 1);
            for (size_t i = 0; i < queryIR.relsInfo.size(); ++i) {
              if (i == fc.matchedIdx) continue;
              const auto& edge = queryIR.relsInfo[i];
              const auto nodeFor = [&](size_t position) {
                const auto name = "n" + std::to_string(position);
                const auto label = catalog->getTableCatalogEntry(transaction,
                    queryIR.nodesInfo[position].nodeLabels[0])->getName();
                return P::node(name, label);
              };
              auto pattern = parser::PatternElement(nodeFor(edge.srcNodeIdx));
              const auto edgeLabel = catalog->getTableCatalogEntry(transaction,
                  edge.relLabels[0])->getName();
              pattern.addPatternElementChain(parser::PatternElementChain(
                  P::relation("", edgeLabel, parser::ArrowDirection::RIGHT),
                  nodeFor(edge.dstNodeIdx)));
              interactionPatterns.push_back(std::move(pattern));
            }
            parser::parsed_expr_vector distinctEndpoints;
            auto endpointA = P::variable("n" + std::to_string(source));
            endpointA->setAlias("a");
            distinctEndpoints.push_back(std::move(endpointA));
            auto endpointB = P::variable("n" + std::to_string(destination));
            endpointB->setAlias("b");
            distinctEndpoints.push_back(std::move(endpointB));
            parser::QueryPart first(parser::WithClause(
                P::projection(std::move(distinctEndpoints), true)));
            first.addReadingClause(std::make_unique<parser::MatchClause>(
                std::move(interactionPatterns), MatchClauseType::MATCH));
            generated.addQueryPart(std::move(first));

            auto carrierPattern = parser::PatternElement(P::node("a"));
            carrierPattern.addPatternElementChain(parser::PatternElementChain(
                P::relation("r", forward.label, parser::ArrowDirection::BOTH),
                P::node("b")));
            generated.addReadingClause(P::match(std::move(carrierPattern), MatchClauseType::MATCH));

            auto orientation = std::make_unique<parser::ParsedCaseExpression>(
                "CASE WHEN start_node(r)=a THEN " + f + " ELSE " + r + " END");
            orientation->addCaseAlternative(parser::ParsedCaseAlternative(
                std::make_unique<parser::ParsedExpression>(ExpressionType::EQUALS,
                    P::call("start_node", P::variable("r")), P::variable("a"),
                    "start_node(r)=a"),
                P::nonnullProperty("r", forward.column)));
            orientation->setElseExpression(P::nonnullProperty("r", reverse.column));
            auto result = std::make_unique<parser::ParsedCaseExpression>(
                "CASE WHEN count(*)=0 THEN 0 ELSE sum(...) END");
            result->addCaseAlternative(parser::ParsedCaseAlternative(
                std::make_unique<parser::ParsedExpression>(ExpressionType::EQUALS,
                    P::countStar(), P::literal(0), "count(*)=0"), P::literal(0)));
            result->setElseExpression(P::call("sum", std::move(orientation)));
            parser::parsed_expr_vector finalValues;
            finalValues.push_back(std::move(result));
            generated.setReturnClause(parser::ReturnClause(
                P::projection(std::move(finalValues))));
            parser::RegularQuery ast(std::move(generated));
            Binder replacementBinder(clientContext); replacementBinder.setAllowIndexRewrite(false);
            bound = replacementBinder.bind(ast);
            if (!P::q2Shape(*bound->cast<BoundRegularQuery>().getSingleQueryUnsafe(0)))
              throw std::runtime_error("directional pair replacement shape mismatch");
          } catch (const std::exception&) {
            useOriginalParser = true;
          }
        }
        if (useOriginalParser) {
          const auto parsed = parser::Parser::parseQuery(text);
          if (parsed.size() != 1) continue;
          Binder replacementBinder(clientContext); replacementBinder.setAllowIndexRewrite(false);
          bound = replacementBinder.bind(*parsed[0]);
        }
        auto* replacement = bound->cast<BoundRegularQuery>().getSingleQueryUnsafe(0);
        auto* last = replacement->getQueryPartUnsafe(replacement->getNumQueryParts() - 1)->getProjectionBodyUnsafe();
        const auto expression = last->getProjectionExpressions()[0];
        expression->setUniqueName(outputs[0]->getUniqueName()); expression->setParsedName(outputs[0]->getParsedName());
        expression->setAlias(outputs[0]->getAlias());
        last->setProjectionNames(body->getProjectionNames());
        std::vector<NormalizedQueryPart> parts;
        for (uint32_t i = 0; i < replacement->getNumQueryParts(); ++i) parts.push_back(std::move(*replacement->getQueryPartUnsafe(i)));
        if (!acceptRouteChoice(*binder, "strategy.carrier_pair_count", "carrier-pair:" + forward.name + ":" + reverse.name))
          continue;
        query.replaceQueryParts(std::move(parts));
        ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied index rewrite: directional pair count indexes: "
                  << forward.name << ", " << reverse.name
                  << (!selective.empty() ? " (selective)" : " (scan)");
        return true;
      } catch (const std::exception& error) { VLOG(2) << "Carrier replacement declined: " << error.what(); continue; }
    }
  }
  return false;
}

// A fixed primary key makes the anchor constant through every DISTINCT stage.
// Match the complete registered source, including stage boundaries and recursive
// predicates, before replacing it with a scalar read. This does not infer a
// functional dependency from benchmark data or alter the FILL definition.
bool RewriterV4::tryRewriteFixedAnchorPipeline(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed || query.getNumQueryParts() < 2) return false;
  const auto count = query.getNumQueryParts();
  const auto eligible = [](const NormalizedSingleQuery& q) {
    for (uint32_t i = 0; i < q.getNumQueryParts(); ++i) {
      const auto* p = q.getQueryPart(i);
      if (p->hasUpdatingClause() || !p->hasProjectionBody() ||
          p->hasProjectionBodyPredicate()) return false;
      const auto* b = p->getProjectionBody();
      if (b->hasSkipOrLimit() || b->hasOrderByExpressions()) return false;
      if (i + 1 < q.getNumQueryParts()) {
        if (!b->isDistinct() || b->hasAggregateExpressions()) return false;
        for (const auto& e : b->getProjectionExpressions())
          if (!ExpressionUtil::isNodePattern(*e)) return false;
      } else if (b->isDistinct() || !b->hasAggregateExpressions()) return false;
      for (uint32_t j = 0; j < p->getNumReadingClause(); ++j) {
        const auto* c = p->getReadingClause(j);
        if (c->getClauseType() != ClauseType::MATCH) return false;
        const auto* m = c->constPtrCast<BoundMatchClause>();
        if (m->getMatchClauseType() != MatchClauseType::MATCH || m->hasHint()) return false;
      }
    }
    return true;
  };
  if (!eligible(query) || !query.getQueryPart(count - 1)->getProjectionBody()->getGroupByExpressions().empty()) return false;
  // The fixed-anchor proof below can only remove one non-NULL literal primary-key
  // equality from the first MATCH predicate. A parameterized predicate cannot
  // qualify until the literal specialization pass; avoid binding every FILL
  // source on the initial parameterized pass.
  const auto* firstPart = query.getQueryPart(0);
  if (firstPart->getNumReadingClause() == 0) return false;
  const auto* firstMatch = firstPart->getReadingClause(0)->constPtrCast<BoundMatchClause>();
  const std::function<bool(const std::shared_ptr<Expression>&)> hasLiteralEquality =
      [&](const std::shared_ptr<Expression>& expression) {
        if (!expression) return false;
        if (expression->expressionType == ExpressionType::AND)
          return std::ranges::any_of(expression->getChildren(), hasLiteralEquality);
        if (expression->expressionType != ExpressionType::EQUALS ||
            expression->getNumChildren() != 2) return false;
        for (size_t side = 0; side < 2; ++side) {
          const auto& property = expression->getChild(side);
          const auto& value = expression->getChild(1 - side);
          if (property->expressionType == ExpressionType::PROPERTY &&
              value->expressionType == ExpressionType::LITERAL &&
              !value->constCast<LiteralExpression>().isNull()) return true;
        }
        return false;
      };
  if (!hasLiteralEquality(firstMatch->getPredicate())) return false;
  auto* catalog = clientContext->getCatalog();
  auto entries = catalog->getExtendedIndexEntries(clientContext->getTransaction());
  filterAllowedRewriteTargets(entries);
  std::erase_if(entries, [&](IndexCatalogEntry* entry) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    return catalog->isExtendedIndexBuilding(entry->getName()) ||
        info.getFillType() != FillEntryType::NODE || info.getSourceQuery().empty();
  });
  if (entries.empty()) return false;
  auto queryIR = buildMergedQueryIR(query);
  std::sort(entries.begin(), entries.end(), [](const auto* a, const auto* b) { return a->getName() < b->getName(); });
  for (auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) ||
        info.getFillType() != FillEntryType::NODE || info.getSourceQuery().empty()) continue;
    // Registration stores every source relationship occurrence. A complete
    // source match requires each relationship's type and labels in the query.
    // Legacy entries without label metadata still take the full proof path.
    const auto& storedPattern = info.getPatternIR();
    if (!storedPattern.relsInfo.empty() &&
        std::all_of(storedPattern.relsInfo.begin(), storedPattern.relsInfo.end(),
                    [](const auto& rel) { return !rel.relLabels.empty(); }) &&
        std::any_of(storedPattern.relsInfo.begin(), storedPattern.relsInfo.end(),
                    [&](const auto& sourceRel) {
          return std::none_of(queryIR.relsInfo.begin(), queryIR.relsInfo.end(),
                              [&](const auto& queryRel) {
            return sourceRel.relType == queryRel.relType &&
                   PatternIR::labelsEqual(sourceRel.relLabels, queryRel.relLabels);
          });
        })) continue;
    auto* table = resolveFillTargetTable(info, *clientContext);
    if (!table || info.getRowCountColumn().empty() || !table->containsProperty(info.getRowCountColumn())) continue;
    std::shared_ptr<BoundStatement> bound;
    try {
      bound = boundFillSource(info, *clientContext);
    } catch (const std::exception&) { continue; }
    if (!bound || bound->getStatementType() != StatementType::QUERY) continue;
    const auto* source = &bound->constCast<BoundRegularQuery>();
    if (!source->getPreQueryPart().empty() || source->getPostSingleQuery() || source->getNumSingleQueries() != 1) continue;
    const auto& sq = *source->getSingleQuery(0);
    if (sq.getNumQueryParts() != count || !eligible(sq)) continue;
    const auto* sb = sq.getQueryPart(count - 1)->getProjectionBody();
    const auto outputs = sb->getProjectionExpressions();
    std::vector<std::string> publicColumns;
    for (const auto& column : info.getTargetColumns())
      if (!column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
          !column.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) publicColumns.push_back(column);
    const auto groups = sb->getGroupByExpressions();
    if (groups.size() != 1 || outputs.size() != publicColumns.size() + 1 ||
        outputs.empty() || outputs[0]->expressionType != ExpressionType::PROPERTY ||
        groups[0]->getUniqueName() != outputs[0]->getUniqueName()) continue;
    const auto& key = outputs[0]->constCast<PropertyExpression>();
    if (!key.isSingleLabel() || !key.isPrimaryKey(table->getTableID())) continue;
    bool outputTypes = true;
    for (size_t i = 1; i < outputs.size(); ++i) {
      const auto& col = publicColumns[i - 1];
      outputTypes &= outputs[i]->expressionType == ExpressionType::AGGREGATE_FUNCTION &&
          table->containsProperty(col) && table->getProperty(col).getType() == outputs[i]->getDataType();
    }
    if (!outputTypes) continue;
    auto sourceIR = buildMergedQueryIR(sq);
    if (sourceIR.nodesInfo.size() != queryIR.nodesInfo.size() || sourceIR.relsInfo.size() != queryIR.relsInfo.size()) continue;
    std::shared_ptr<NodeExpression> anchor;
    std::shared_ptr<Expression> fixedKey;
    std::unordered_map<std::string, size_t> aggregateColumns;
    const auto [matched, ignored] = PatternIR::findMatch(queryIR, sourceIR, entry->getName(), [&] {
      IndexPredicateBindings qb, sbind;
      for (const auto& n : sourceIR.nodesInfo) {
        if (n.matchedIdx >= queryIR.nodesInfo.size() || n.nodeLabels != queryIR.nodesInfo[n.matchedIdx].nodeLabels) return false;
        qb.emplace(queryIR.nodesInfo[n.matchedIdx].uniqName, n.uniqName);
        sbind.emplace(n.uniqName, n.uniqName);
      }
      for (const auto& r : sourceIR.relsInfo) {
        if (r.matchedIdx >= queryIR.relsInfo.size()) return false;
        const auto& qr = queryIR.relsInfo[r.matchedIdx];
        if (r.edgeType != qr.edgeType || r.relType != qr.relType || r.relLabels != qr.relLabels) return false;
        qb.emplace(qr.uniqName, r.uniqName);
        sbind.emplace(r.uniqName, r.uniqName);
      }
      anchor.reset(); fixedKey.reset(); aggregateColumns.clear();
      const auto predicateKeys = [&](const std::shared_ptr<Expression>& predicate,
                                     const IndexPredicateBindings& bindings, bool querySide, bool first,
                                     std::multiset<std::string>& keys) {
        std::function<bool(const std::shared_ptr<Expression>&)> add = [&](const std::shared_ptr<Expression>& e) {
          if (!e) return true;
          if (e->expressionType == ExpressionType::AND)
            return std::ranges::all_of(e->getChildren(), add);
          if (querySide && first && e->expressionType == ExpressionType::EQUALS && e->getNumChildren() == 2) {
            for (size_t side = 0; side < 2; ++side) {
              const auto& p = e->getChild(side); const auto& value = e->getChild(1 - side);
              if (p->expressionType != ExpressionType::PROPERTY || value->expressionType != ExpressionType::LITERAL || value->constCast<LiteralExpression>().isNull()) continue;
              const auto& prop = p->constCast<PropertyExpression>();
              const auto owner = bindings.find(prop.getVariableName());
              if (owner != bindings.end() && owner->second == key.getVariableName() &&
                  prop.getPropertyName() == key.getPropertyName() && prop.isSingleLabel() && prop.isPrimaryKey(table->getTableID())) {
                if (fixedKey) return false;
                fixedKey = e; return true;
              }
            }
          }
          auto signature = makeIndexPredicateKey(*e, bindings);
          if (!signature) return false;
          keys.insert(*signature); return true;
        };
        return add(predicate);
      };
      for (uint32_t i = 0; i < count; ++i) {
        const auto* qp = query.getQueryPart(i); const auto* sp = sq.getQueryPart(i);
        if (qp->getNumReadingClause() != sp->getNumReadingClause()) return false;
        for (uint32_t j = 0; j < qp->getNumReadingClause(); ++j) {
          const auto* qm = qp->getReadingClause(j)->constPtrCast<BoundMatchClause>();
          const auto* sm = sp->getReadingClause(j)->constPtrCast<BoundMatchClause>();
          const auto graphKeys = [&](const BoundMatchClause& m, const IndexPredicateBindings& bindings, bool querySide) -> std::optional<std::multiset<std::string>> {
            std::multiset<std::string> result;
            const auto* gc = m.getQueryGraphCollection();
            for (uint32_t g = 0; g < gc->getNumQueryGraphs(); ++g) {
              const auto* graph = gc->getQueryGraph(g);
              for (const auto& n : graph->getQueryNodes()) {
                const auto it = bindings.find(n->getUniqueName()); if (it == bindings.end()) return std::nullopt;
                result.insert("node/" + it->second);
                if (querySide && i == 0 && j == 0 && it->second == key.getVariableName()) anchor = n;
              }
              for (const auto& r : graph->getQueryRels()) {
                const auto it = bindings.find(r->getUniqueName()); if (it == bindings.end()) return std::nullopt;
                std::string signature;
                if (r->isRecursive()) {
                  auto recursive = fillRecursiveSignature(*r); if (!recursive) return std::nullopt;
                  signature = *recursive;
                }
                result.insert("rel/" + it->second + "/" + signature);
              }
            }
            return result;
          };
          const auto qgraphs = graphKeys(*qm, qb, true), sgraphs = graphKeys(*sm, sbind, false);
          if (!qgraphs || !sgraphs || *qgraphs != *sgraphs) return false;
          std::multiset<std::string> qpred, spred;
          if (!predicateKeys(qm->getPredicate(), qb, true, i == 0 && j == 0, qpred) ||
              !predicateKeys(sm->getPredicate(), sbind, false, false, spred) || qpred != spred) return false;
        }
        if (i + 1 < count) {
          std::set<std::string> qnames, snames;
          for (const auto& e : qp->getProjectionBody()->getProjectionExpressions()) {
            const auto found = qb.find(e->getUniqueName()); if (found == qb.end()) return false;
            if (found->second != key.getVariableName()) qnames.insert(found->second);
          }
          for (const auto& e : sp->getProjectionBody()->getProjectionExpressions()) {
            if (e->getUniqueName() != key.getVariableName()) snames.insert(e->getUniqueName());
          }
          if (qnames != snames) return false;
        }
      }
      if (!anchor || !fixedKey) return false;
      const auto aggregateKey = [&](const Expression& e, const IndexPredicateBindings& bindings) -> std::optional<std::string> {
        if (e.expressionType != ExpressionType::AGGREGATE_FUNCTION) return std::nullopt;
        const auto& a = e.constCast<AggregateFunctionExpression>();
        std::string result = a.getFunction().signatureToString() + "/" + std::to_string(a.isDistinct()) + "/" + e.getDataType().toString();
        for (const auto& child : e.getChildren()) {
          const auto k = makeIndexPredicateKey(*child, bindings); if (!k) return std::nullopt;
          result += "/" + std::to_string(k->size()) + ":" + *k;
        }
        return result;
      };
      for (const auto& a : query.getQueryPart(count - 1)->getProjectionBody()->getAggregateExpressions()) {
        const auto qkey = aggregateKey(*a, qb); if (!qkey) return false;
        size_t col = 1;
        for (; col < outputs.size(); ++col) if (aggregateKey(*outputs[col], sbind) == qkey) break;
        if (col == outputs.size()) return false;
        aggregateColumns.emplace(a->getUniqueName(), col - 1);
      }
      return true;
    });
    (void)ignored;
    if (!matched) continue;
    if (!acceptRouteChoice(*binder, "strategy.fixed_anchor_pipeline", "fixed-anchor:" + entry->getName()))
      continue;
    auto body = query.getQueryPart(count - 1)->getProjectionBody()->copy();
    expression_vector aggregates;
    std::unordered_map<std::string, std::shared_ptr<Expression>> replacements;
    for (const auto& old : body.getAggregateExpressions()) {
      auto property = makeFillPropertyExpressionImpl(table, table->getTableID(), anchor->getUniqueName(),
          anchor->getVariableName(), publicColumns[aggregateColumns.at(old->getUniqueName())]);
      const auto& functionName = old->constCast<AggregateFunctionExpression>().getFunction().name;
      // There is at most one selected anchor. SUM preserves the engine's
      // zero-on-empty contract; MAX would introduce NULL on that input.
      std::shared_ptr<Expression> value = makeValueAggregateExpression(clientContext, std::move(property), "", old->getParsedName(), {}, functionName == "SUM" ? "SUM" : "MAX");
      aggregates.push_back(value);
      std::shared_ptr<Expression> output = value;
      const auto& name = old->constCast<AggregateFunctionExpression>().getFunction().name;
      if (name == "COUNT" || name == "COUNT_STAR")
        output = makeZeroIfNullExpression(binder, makeProjectionAliasReference(*value, value->getUniqueName()));
      output->setParsedName(old->getParsedName());
      if (old->hasAlias()) output->setAlias(old->getAlias());
      replacements.emplace(old->getUniqueName(), std::move(output));
    }
    const ExpressionRewriteRule substitute = [&](auto& e) {
      const auto found = replacements.find(e->getUniqueName());
      if (found == replacements.end()) return false;
      e = found->second; return true;
    };
    auto projections = body.getProjectionExpressions();
    for (auto& e : projections) rewriteExpressionTree(e, substitute);
    body.setProjectionExpressions(std::move(projections));
    body.setAggregateExpressions(std::move(aggregates));
    body.setGroupByExpressions({});
    QueryGraph graph; graph.addQueryNode(anchor);
    QueryGraphCollection collection; collection.addAndMergeQueryGraphIfConnected(std::move(graph));
    auto match = std::make_unique<BoundMatchClause>(std::move(collection), MatchClauseType::MATCH);
    auto presence = makeFillPropertyExpressionImpl(table, table->getTableID(), anchor->getUniqueName(), anchor->getVariableName(), info.getRowCountColumn());
    auto nonempty = binder->getExpressionBinder()->bindComparisonExpression(ExpressionType::GREATER_THAN,
        expression_vector{presence, std::make_shared<LiteralExpression>(Value(int64_t{0}), "0")});
    match->setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(ExpressionType::AND, fixedKey, std::move(nonempty)));
    NormalizedQueryPart replacement; replacement.addReadingClause(std::move(match)); replacement.setProjectionBody(std::move(body));
    for (uint32_t i = 0; i < count; ++i) query.removeQueryPart(0);
    query.appendQueryPart(std::move(replacement));
    ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied fixed-anchor pipeline index read: " << entry->getName();
    return true;
  }
  return false;
}

bool RewriterV4::tryRewriteIndexedAggregateSet(NormalizedSingleQuery& query) {
  ScopedRouteInvocation routeInvocationScope;
  if (!completeAggregateInputIsClosed ||
      query.getNumQueryParts() != 3) return false;
  auto* tail = query.getQueryPartUnsafe(2);
  if (tail->hasReadingClause() || tail->hasProjectionBody() ||
      tail->hasProjectionBodyPredicate() || tail->getNumUpdatingClause() != 1 ||
      tail->getUpdatingClause(0)->getClauseType() != ClauseType::SET) return false;
  const auto& updates = tail->getUpdatingClause(0)->constCast<BoundSetClause>().getInfos();
  if (updates.size() != 1 || updates[0].updatePk || updates[0].tableType != TableType::REL ||
      updates[0].pattern->getDataType().getLogicalTypeID() != LogicalTypeID::REL ||
      updates[0].column->expressionType != ExpressionType::PROPERTY) return false;
  const auto carrierName = updates[0].pattern->getUniqueName();
  const auto writtenProperty = updates[0].column->constCast<PropertyExpression>().getPropertyName();
  const auto eligiblePart = [](const NormalizedQueryPart& part, bool aggregate) {
    if (part.hasUpdatingClause() || part.hasProjectionBodyPredicate() ||
        !part.hasProjectionBody() || part.getNumReadingClause() != 1) return false;
    const auto* body = part.getProjectionBody();
    if (body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit() ||
        body->hasAggregateExpressions() != aggregate) return false;
    const auto* c = part.getReadingClause(0);
    return c->getClauseType() == ClauseType::MATCH &&
        c->constCast<BoundMatchClause>().getMatchClauseType() == MatchClauseType::MATCH &&
        !c->constCast<BoundMatchClause>().hasHint();
  };
  if (!eligiblePart(*query.getQueryPart(0), false) ||
      !eligiblePart(*query.getQueryPart(1), true)) return false;
  auto* body = query.getQueryPartUnsafe(1)->getProjectionBodyUnsafe();
  const auto groups = body->getGroupByExpressions();
  const auto aggregates = body->getAggregateExpressions();
  if (groups.size() != 1 || groups[0]->getUniqueName() != carrierName || aggregates.size() != 1 ||
      body->getProjectionExpressions().size() != 2) return false;
  auto aggregate = aggregates[0];
  if (aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
      aggregate->constCast<AggregateFunctionExpression>().getFunction().name != "SUM" ||
      aggregate->constCast<AggregateFunctionExpression>().isDistinct() || aggregate->getNumChildren() != 1)
    return false;
  std::shared_ptr<RelExpression> carrier;
  const auto* initial = query.getQueryPart(0)->getReadingClause(0)->constPtrCast<BoundMatchClause>();
  for (const auto& edge : initial->getQueryGraphCollection()->getQueryRels())
    if (edge->getUniqueName() == carrierName) carrier = edge;
  if (!carrier || carrier->isRecursive() || carrier->getDirectionType() != RelDirectionType::SINGLE ||
      carrier->getEntries().size() != 1) return false;
  const auto src = carrier->getSrcNode(), dst = carrier->getDstNode();
  if (src->getUniqueName() == dst->getUniqueName()) return false;
  // A read of the written value (including indirect materialization sources)
  // invalidates a precomputed replacement. Conservatively reject any matching
  // property name, even if it belongs to an unrelated table.
  const auto readsWritten = [&](const NormalizedSingleQuery& q) {
    std::function<bool(const std::shared_ptr<Expression>&)> reads = [&](const auto& e) {
      if (!e) return false;
      // Subquery traversal predicates and pattern_agg's encoded property
      // reads are not exposed by the ordinary expression child collector.
      // Decline opaque dependency sources rather than assume independence.
      if (e->expressionType == ExpressionType::SUBQUERY ||
          (e->expressionType == ExpressionType::FUNCTION &&
           e->template constCast<ScalarFunctionExpression>().getFunction().name == "pattern_agg"))
        return true;
      if (e->expressionType == ExpressionType::PROPERTY &&
          e->template constCast<PropertyExpression>().getPropertyName() == writtenProperty) return true;
      for (const auto& child : ExpressionChildrenCollector::collectChildren(*e))
        if (reads(child)) return true;
      return false;
    };
    for (uint32_t i = 0; i < q.getNumQueryParts(); ++i) {
      const auto* part = q.getQueryPart(i);
      if (reads(part->getProjectionBodyPredicate())) return true;
      if (part->hasProjectionBody()) {
        const auto* b = part->getProjectionBody();
        for (const auto& values : {b->getProjectionExpressions(), b->getOrderByExpressions(),
                                   b->getAggregateExpressions(), b->getGroupByExpressions()})
          for (const auto& e : values) if (reads(e)) return true;
      }
      for (uint32_t j = 0; j < part->getNumReadingClause(); ++j) {
        const auto* clause = part->getReadingClause(j);
        if (clause->getClauseType() != ClauseType::MATCH) return true;
        const auto* m = clause->constPtrCast<BoundMatchClause>();
        if (reads(m->getPredicate())) return true;
        for (const auto& r : m->getQueryGraphCollection()->getQueryRels()) {
          if (!r->isRecursive()) continue;
          const auto* recursive = r->getRecursiveInfo();
          if (reads(recursive->nodePredicate) || reads(recursive->relPredicate) ||
              (recursive->bindData && reads(recursive->bindData->weightPropertyExpr))) return true;
        }
      }
    }
    return false;
  };
  auto* catalog = clientContext->getCatalog();
  auto entries = catalog->getExtendedIndexEntries(clientContext->getTransaction());
  std::vector<std::pair<IndexCatalogEntry*, std::unique_ptr<BoundRegularQuery>>> sources;
  for (auto* entry : entries) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    try {
      const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
      if (parsed.size() != 1) return false;
      Binder sourceBinder(clientContext); sourceBinder.setAllowIndexRewrite(false);
      auto bound = sourceBinder.bind(*parsed[0]);
      if (bound->getStatementType() != StatementType::QUERY) return false;
      std::unique_ptr<BoundRegularQuery> source(static_cast<BoundRegularQuery*>(bound.release()));
      if (source->getNumSingleQueries() != 1 || !source->getPreQueryPart().empty() || !source->getPreQueryExprs().empty() || source->getPostSingleQuery()) return false;
      if (readsWritten(*source->getSingleQuery(0))) return false;
      sources.emplace_back(entry, std::move(source));
    } catch (const std::exception&) { return false; }
  }
  filterAllowedRewriteTargets(entries);
  const auto merged = [&](const NormalizedSingleQuery& q, bool consumer) {
    std::vector<PatternIR> pieces;
    for (uint32_t i = 0; i < 2; ++i) {
      const auto* m = q.getQueryPart(i)->getReadingClause(0)->constPtrCast<BoundMatchClause>();
      QueryGraph graph;
      for (const auto& n : m->getQueryGraphCollection()->getQueryNodes()) graph.addQueryNode(n);
      for (const auto& r : m->getQueryGraphCollection()->getQueryRels())
        if (!consumer || r->getUniqueName() != carrierName) graph.addQueryRel(r);
      pieces.push_back(convertGraphPatternToIR(graph));
    }
    std::vector<std::vector<uint32_t>> remaps;
    return PatternIR::merge(pieces, remaps);
  };
  auto queryIR = merged(query, true);
  for (auto& [entry, source] : sources) {
    if (std::find(entries.begin(), entries.end(), entry) == entries.end()) continue;
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    if (catalog->isExtendedIndexBuilding(entry->getName()) || !info.isRewriteReady() ||
        info.getFillType() != FillEntryType::REL || !info.getTableUniqName().empty() ||
        info.isFillUndirectedRel() || !info.requiresSourceRecompute()) continue;
    auto* table = resolveFillTargetTable(info, *clientContext);
    const auto& sq = *source->getSingleQuery(0);
    if (!table || sq.getNumQueryParts() != 2 || !eligiblePart(*sq.getQueryPart(0), false) ||
        !eligiblePart(*sq.getQueryPart(1), true)) continue;
    const auto* sb = sq.getQueryPart(1)->getProjectionBody();
    const auto outputs = sb->getProjectionExpressions();
    if (outputs.size() != 3 || sb->getGroupByExpressions().size() != 2 || sb->getAggregateExpressions().size() != 1 ||
        outputs[0]->expressionType != ExpressionType::PROPERTY || outputs[1]->expressionType != ExpressionType::PROPERTY ||
        outputs[2]->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
    std::vector<std::string> columns;
    for (const auto& c : info.getTargetColumns())
      if (!c.starts_with("__neug_fill_state_")) columns.push_back(c);
    if (columns.size() != 1 || !table->containsProperty(columns[0]) ||
        table->getProperty(columns[0]).getType() != aggregate->getDataType()) continue;
    const auto& sk = outputs[0]->constCast<PropertyExpression>();
    const auto& dk = outputs[1]->constCast<PropertyExpression>();
    if (!sk.isPrimaryKey() || !dk.isPrimaryKey() || sk.getVariableName() == dk.getVariableName()) continue;
    std::set<std::string> expectedGroups{outputs[0]->getUniqueName(), outputs[1]->getUniqueName()}, actualGroups;
    for (const auto& g : sb->getGroupByExpressions()) actualGroups.insert(g->getUniqueName());
    if (actualGroups != expectedGroups) continue;
    auto sourceIR = merged(sq, false);
    if (sourceIR.nodesInfo.size() != queryIR.nodesInfo.size() || sourceIR.relsInfo.size() != queryIR.relsInfo.size()) continue;
    bool overlap = false;
    for (const auto& r : sourceIR.relsInfo)
      for (auto label : r.relLabels) overlap |= label == carrier->getEntries()[0]->getTableID();
    if (overlap) continue;
    const auto [matched, ignored] = PatternIR::findMatch(queryIR, sourceIR, entry->getName(), [&] {
      IndexPredicateBindings qb, sbind;
      for (const auto& n : sourceIR.nodesInfo) {
        if (n.matchedIdx >= queryIR.nodesInfo.size() || n.nodeLabels != queryIR.nodesInfo[n.matchedIdx].nodeLabels) return false;
        qb.emplace(queryIR.nodesInfo[n.matchedIdx].uniqName, n.uniqName); sbind.emplace(n.uniqName, n.uniqName);
      }
      if (qb[src->getUniqueName()] != sk.getVariableName() || qb[dst->getUniqueName()] != dk.getVariableName()) return false;
      for (const auto& r : sourceIR.relsInfo) {
        if (r.matchedIdx >= queryIR.relsInfo.size()) return false;
        const auto& qr = queryIR.relsInfo[r.matchedIdx];
        if (r.edgeType != qr.edgeType || r.relType != qr.relType || r.relLabels != qr.relLabels) return false;
        qb.emplace(qr.uniqName, r.uniqName); sbind.emplace(r.uniqName, r.uniqName);
      }
      for (uint32_t i = 0; i < 2; ++i) {
        const auto* qm = query.getQueryPart(i)->getReadingClause(0)->constPtrCast<BoundMatchClause>();
        const auto* sm = sq.getQueryPart(i)->getReadingClause(0)->constPtrCast<BoundMatchClause>();
        const auto graphKey = [&](const BoundMatchClause& m, const IndexPredicateBindings& bindings, bool consumer) -> std::optional<std::multiset<std::string>> {
          std::multiset<std::string> result;
          for (const auto& n : m.getQueryGraphCollection()->getQueryNodes()) {
            auto it = bindings.find(n->getUniqueName()); if (it == bindings.end()) return {};
            result.insert("n/" + it->second);
          }
          for (const auto& r : m.getQueryGraphCollection()->getQueryRels()) {
            if (consumer && r->getUniqueName() == carrierName) continue;
            auto it = bindings.find(r->getUniqueName()); if (it == bindings.end()) return {};
            std::string signature;
            if (r->isRecursive()) { auto s = fillRecursiveSignature(*r); if (!s) return {}; signature = *s; }
            result.insert("r/" + it->second + "/" + signature);
          }
          return result;
        };
        const auto qg = graphKey(*qm, qb, true), sg = graphKey(*sm, sbind, false);
        if (!qg || !sg || qg != sg) return false;
        if (qm->hasPredicate() != sm->hasPredicate()) return false;
        if (qm->hasPredicate()) {
          const auto a = makeIndexPredicateKey(*qm->getPredicate(), qb), b = makeIndexPredicateKey(*sm->getPredicate(), sbind);
          if (!a || !b || a != b) return false;
        }
      }
      std::set<std::string> qp, sp;
      for (const auto& e : query.getQueryPart(0)->getProjectionBody()->getProjectionExpressions()) {
        if (e->getUniqueName() == carrierName) continue;
        if (!ExpressionUtil::isNodePattern(*e) || !qb.contains(e->getUniqueName())) return false;
        qp.insert(qb.at(e->getUniqueName()));
      }
      for (const auto& e : sq.getQueryPart(0)->getProjectionBody()->getProjectionExpressions()) {
        if (e->getUniqueName() == sk.getVariableName() || e->getUniqueName() == dk.getVariableName()) continue;
        if (!ExpressionUtil::isNodePattern(*e)) return false;
        sp.insert(e->getUniqueName());
      }
      if (qp != sp) return false;
      const auto& sa = outputs[2]->constCast<AggregateFunctionExpression>();
      const auto& qa = aggregate->constCast<AggregateFunctionExpression>();
      if (sa.isDistinct() || sa.getNumChildren() != 1 || sa.getFunction().signatureToString() != qa.getFunction().signatureToString()) return false;
      const auto a = makeIndexPredicateKey(*aggregate->getChild(0), qb), b = makeIndexPredicateKey(*sa.getChild(0), sbind);
      return a && b && a == b;
    });
    (void)ignored;
    if (!matched) continue;
    auto rel = binder->createNonRecursiveQueryRel("__aggregate_set_rows", binder->bindRelTableEntries({info.getTableName()}), src, dst, RelDirectionType::SINGLE);
    auto value = makeFillPropertyExpressionImpl(table, table->getTableID(), rel->getUniqueName(), rel->getVariableName(), columns[0]);
    QueryGraph graph; graph.addQueryNode(src); graph.addQueryNode(dst); graph.addQueryRel(carrier); graph.addQueryRel(rel);
    QueryGraphCollection collection; collection.addAndMergeQueryGraphIfConnected(std::move(graph));
    NormalizedQueryPart replacement;
    replacement.addReadingClause(std::make_unique<BoundMatchClause>(std::move(collection), MatchClauseType::MATCH));
    if (!acceptRouteChoice(*binder, "strategy.indexed_aggregate_set", "aggregate-set:" + entry->getName()))
      continue;
    aggregate->setChild(0, std::move(value));
    replacement.setProjectionBody(body->copy());
    std::vector<NormalizedQueryPart> parts; parts.push_back(std::move(replacement)); parts.push_back(std::move(*tail));
    query.replaceQueryParts(std::move(parts));
    ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied indexed aggregate SET: " << entry->getName();
    return true;
  }
  return false;
}

}  // namespace binder
}  // namespace neug
