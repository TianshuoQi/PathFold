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

// This value is evaluated on retained rows. An INT64 SUM distributes over
// repeated rows in the execution engine's wrapping arithmetic domain; MIN/MAX
// simply ignore their positive multiplicity. Admit only deterministic, total
// expressions so removing repeated evaluations cannot hide errors or change
// side effects. Floating arithmetic, division, casts, subqueries and arbitrary
// functions require separate proofs. The caller checks every binding survives.
static bool isTotalRetainedCaseCondition(const std::shared_ptr<Expression>& condition);

static bool isTotalStringRowExpression(const std::shared_ptr<Expression>& expression) {
  if (expression == nullptr ||
      expression->getDataType().getLogicalTypeID() != LogicalTypeID::STRING) return false;
  if (expression->expressionType == ExpressionType::LITERAL) return true;
  if (expression->expressionType == ExpressionType::PROPERTY)
    return expression->constPtrCast<PropertyExpression>()->isSingleLabel();
  if (expression->expressionType != ExpressionType::CASE_ELSE) return false;
  const auto* guarded = expression->constPtrCast<CaseExpression>();
  if (!isTotalStringRowExpression(guarded->getElseExpression())) return false;
  for (uint32_t i = 0; i < guarded->getNumCaseAlternatives(); ++i) {
    const auto* alternative = guarded->getCaseAlternative(i);
    if (!isTotalRetainedCaseCondition(alternative->whenExpression) ||
        !isTotalStringRowExpression(alternative->thenExpression)) return false;
  }
  return true;
}

static bool isTotalInt64RowExpression(const std::shared_ptr<Expression>& expression) {
  if (expression == nullptr ||
      expression->getDataType().getLogicalTypeID() != LogicalTypeID::INT64) return false;
  if (expression->expressionType == ExpressionType::LITERAL) return true;
  if (expression->expressionType == ExpressionType::PROPERTY)
    return expression->constPtrCast<PropertyExpression>()->isSingleLabel();
  if (expression->expressionType == ExpressionType::FUNCTION) {
    const auto& name = expression->constPtrCast<ScalarFunctionExpression>()->getFunction().name;
    if ((name != "*" && name != "+" && name != "-") || expression->getNumChildren() != 2)
      return false;
    return isTotalInt64RowExpression(expression->getChild(0)) &&
           isTotalInt64RowExpression(expression->getChild(1));
  }
  if (expression->expressionType == ExpressionType::CASE_ELSE) {
    const auto* guarded = expression->constPtrCast<CaseExpression>();
    if (!isTotalInt64RowExpression(guarded->getElseExpression())) return false;
    for (uint32_t i = 0; i < guarded->getNumCaseAlternatives(); ++i) {
      const auto* alternative = guarded->getCaseAlternative(i);
      if (!isTotalRetainedCaseCondition(alternative->whenExpression) ||
          !isTotalInt64RowExpression(alternative->thenExpression)) return false;
    }
    return true;
  }
  return false;
}

static bool stableAverageOperand(const std::shared_ptr<Expression>& expression) {
  if (!expression) return false;
  if (expression->expressionType == ExpressionType::PROPERTY)
    return expression->constPtrCast<PropertyExpression>()->isSingleLabel();
  if (expression->expressionType == ExpressionType::LITERAL) return true;
  if (expression->expressionType != ExpressionType::FUNCTION ||
      expression->getNumChildren() != 2) return false;
  const auto& function =
      expression->constPtrCast<ScalarFunctionExpression>()->getFunction().name;
  if (function != "+" && function != "-" && function != "*" && function != "/")
    return false;
  return stableAverageOperand(expression->getChild(0)) &&
         stableAverageOperand(expression->getChild(1));
}

// True when every graph value the expression reads is a property of a node
// or relationship that `retained` admits (literals read none).
static bool readsOnlyRetained(const std::shared_ptr<Expression>& expression,
                              const std::function<bool(const std::string&)>& retained) {
  if (expression == nullptr) return false;
  if (expression->expressionType == ExpressionType::LITERAL) return true;
  if (expression->expressionType == ExpressionType::PROPERTY)
    return retained(expression->constPtrCast<PropertyExpression>()->getVariableName());
  const auto children = ExpressionChildrenCollector::collectChildren(*expression);
  if (children.empty()) return false;
  return std::all_of(children.begin(), children.end(),
                     [&](const auto& child) { return readsOnlyRetained(child, retained); });
}

// The factors of a tree of binary `*`, left to right.
static void collectProductFactors(const std::shared_ptr<Expression>& expression,
                                  expression_vector& factors) {
  if (expression != nullptr && expression->expressionType == ExpressionType::FUNCTION &&
      expression->getNumChildren() == 2 &&
      expression->constPtrCast<ScalarFunctionExpression>()->getFunction().name == "*") {
    collectProductFactors(expression->getChild(0), factors);
    collectProductFactors(expression->getChild(1), factors);
    return;
  }
  factors.push_back(expression);
}

static std::shared_ptr<Expression> makeInt64Sum(std::shared_ptr<Expression> operand,
                                                std::string uniqueName,
                                                main::ClientContext& context) {
  expression_vector children{std::move(operand)};
  std::vector<LogicalType> types;
  types.push_back(children[0]->getDataType().copy());
  auto* entry = context.getCatalog()->getFunctionEntry(context.getTransaction(), "SUM");
  auto function = function::BuiltInFunctionsUtils::matchAggregateFunction(
      "SUM", types, false, entry->ptrCast<FunctionCatalogEntry>())->copy();
  std::unique_ptr<function::FunctionBindData> data;
  if (function.bindFunc) {
    auto bindInput = function::ScalarBindFuncInput{children, &function, &context, {}};
    data = function.bindFunc(bindInput);
  } else {
    data = std::make_unique<function::FunctionBindData>(LogicalType(function.returnTypeID));
  }
  return std::make_shared<AggregateFunctionExpression>(std::move(function), std::move(data),
                                                       std::move(children), std::move(uniqueName));
}

static bool isTotalRetainedCaseCondition(const std::shared_ptr<Expression>& condition) {
  if (condition == nullptr || condition->getDataType().getLogicalTypeID() != LogicalTypeID::BOOL)
    return false;
  // Binding may fold IS_NULL('constant') into an ordinary BOOL literal.
  if (condition->expressionType == ExpressionType::LITERAL) return true;
  if (condition->getNumChildren() == 1 &&
      (condition->expressionType == ExpressionType::IS_NULL ||
       condition->expressionType == ExpressionType::IS_NOT_NULL)) {
    // COUNT(nullable STRING) becomes a complete executable integer CASE. A
    // later region can weight it without provenance from the first rewrite.
    return isTotalInt64RowExpression(condition->getChild(0)) ||
           isTotalStringRowExpression(condition->getChild(0));
  }
  if (condition->getNumChildren() == 2 &&
      (condition->expressionType == ExpressionType::EQUALS ||
       condition->expressionType == ExpressionType::NOT_EQUALS)) {
    return isTotalInt64RowExpression(condition->getChild(0)) &&
           isTotalInt64RowExpression(condition->getChild(1));
  }
  return false;
}

// A directed single-edge source emits every physical relationship exactly once
// within its ordered endpoint group, including parallel edges as separate
// entities. COUNT(edge) and COUNT(DISTINCT edge) in that source therefore both
// supply a complete-pair DISTINCT count. FILL registration can canonicalize
// the latter to COUNT(*) while preserving its original source text, so the
// query and stored aggregate templates intentionally differ. Do not infer this
// from a small PatternIR alone: a prior stage, disconnected binding, or another
// source relationship can duplicate that edge before aggregation.
static std::optional<size_t> canonicalSingleEdgePairCountColumn(
    const Expression& expression, const catalog::FillIndexAuxInfo& info,
    const PatternIR& indexIR, const PatternIR& queryIR,
    const BoundMatchClause& match, main::ClientContext* context) {
  if (expression.expressionType != ExpressionType::AGGREGATE_FUNCTION ||
      match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
      info.usesWorkloadCompatibility() || info.getSourceQuery().empty() ||
      !hasOrderedDerivedRelEndpoints(info, context) ||
      indexIR.nodesInfo.size() != 2 || indexIR.relsInfo.size() != 1 ||
      queryIR.nodesInfo.size() != 2 || queryIR.relsInfo.size() != 1 ||
      indexIR.relsInfo[0].relType != QueryRelType::NON_RECURSIVE ||
      indexIR.relsInfo[0].edgeType == EdgeType::UNDIRECTED)
    return std::nullopt;
  const auto& aggregate = expression.constCast<AggregateFunctionExpression>();
  if (!aggregate.isDistinct() || aggregate.getFunction().name != "COUNT" ||
      aggregate.getNumChildren() != 1 ||
      aggregate.getChild(0)->expressionType != ExpressionType::PATTERN ||
      aggregate.getChild(0)->getUniqueName() != queryIR.relsInfo[0].uniqName)
    return std::nullopt;
  try {
    const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
    if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY)
      return std::nullopt;
    Binder sourceBinder(context);
    sourceBinder.setAllowIndexRewrite(false);
    const auto statement = sourceBinder.bind(*parsed[0]);
    const auto& source = statement->constCast<BoundRegularQuery>();
    if (source.getNumSingleQueries() != 1 || !source.getPreQueryPart().empty() ||
        source.getPostSingleQuery() || source.getSingleQuery(0)->getNumQueryParts() != 1)
      return std::nullopt;
    const auto& part = *source.getSingleQuery(0)->getQueryPart(0);
    if (part.hasUpdatingClause() || part.getNumReadingClause() != 1 ||
        !part.hasProjectionBody() || part.hasProjectionBodyPredicate() ||
        part.getReadingClause(0)->getClauseType() != ClauseType::MATCH)
      return std::nullopt;
    const auto& sourceMatch = part.getReadingClause(0)->constCast<BoundMatchClause>();
    const auto* graphs = sourceMatch.getQueryGraphCollection();
    if (sourceMatch.getMatchClauseType() != MatchClauseType::MATCH ||
        sourceMatch.getPredicate() != nullptr || graphs->getNumQueryGraphs() != 1)
      return std::nullopt;
    const auto* graph = graphs->getQueryGraph(0);
    const auto pattern = convertGraphPatternToIR(*graph);
    if (pattern.nodesInfo.size() != 2 || pattern.relsInfo.size() != 1 ||
        pattern.relsInfo[0].relType != QueryRelType::NON_RECURSIVE ||
        pattern.relsInfo[0].edgeType == EdgeType::UNDIRECTED)
      return std::nullopt;
    const auto& body = *part.getProjectionBody();
    if (body.isDistinct() || body.hasSkipOrLimit() || body.hasOrderByExpressions())
      return std::nullopt;
    const auto identity = [](const std::shared_ptr<Expression>& value) {
      if (value->expressionType == ExpressionType::PATTERN &&
          value->getDataType().getLogicalTypeID() == LogicalTypeID::NODE)
        return value->getUniqueName();
      if (value->expressionType == ExpressionType::PROPERTY) {
        const auto& property = value->constCast<PropertyExpression>();
        if (property.isSingleLabel() && property.isPrimaryKey())
          return property.getVariableName();
      }
      return std::string{};
    };
    const auto values = body.getProjectionExpressions();
    if (values.size() < 3) return std::nullopt;
    const auto& edge = pattern.relsInfo[0];
    const std::set<std::string> endpoints{
        pattern.nodesInfo.at(edge.srcNodeIdx).uniqName,
        pattern.nodesInfo.at(edge.dstNodeIdx).uniqName};
    const std::set<std::string> keys{identity(values[0]), identity(values[1])};
    if (keys.size() != 2 || keys.contains("") || keys != endpoints)
      return std::nullopt;
    std::set<std::string> groups;
    for (const auto& group : body.getGroupByExpressions()) groups.insert(identity(group));
    if (groups != keys) return std::nullopt;
    for (size_t i = 2; i < values.size(); ++i) {
      const auto column = i - 2;
      if (column >= info.getTargetColumns().size() ||
          info.getTargetColumns()[column].starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
          info.getTargetColumns()[column].starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) ||
          values[i]->expressionType != ExpressionType::AGGREGATE_FUNCTION)
        continue;
      const auto& count = values[i]->constCast<AggregateFunctionExpression>();
      if (count.getFunction().name == "COUNT" &&
          count.getNumChildren() == 1 &&
          count.getChild(0)->expressionType == ExpressionType::PATTERN &&
          count.getChild(0)->getUniqueName() == edge.uniqName)
        return column;
    }
  } catch (const std::exception&) {
    // Missing or opaque provenance cannot justify a DISTINCT relaxation.
  }
  return std::nullopt;
}

}  // namespace

bool RewriterV4::registerCountBackedAggregateTarget(
    const std::shared_ptr<Expression>& expr, BoundMatchClause& matchClause,
    PatternIR& nodesIR, FillIndexAuxInfo& indexInfo, PatternIR& indexIR,
    const std::unordered_set<std::string>* retainedNodeUniqueNames,
    const std::unordered_set<std::string>* retainedRelUniqueNames) {
  if (aggregateEndpointPresenceOnlyCandidate || binder == nullptr || currentQuery_ == nullptr ||
      (indexInfo.getFillType() != FillEntryType::NODE && indexInfo.getFillType() != FillEntryType::REL) ||
      indexIR.relsInfo.empty() ||
      indexInfo.usesWorkloadCompatibility() ||
      matchClause.getMatchClauseType() != MatchClauseType::MATCH ||
      expr == nullptr || expr->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
  // Reject unsupported aggregate shapes before scanning carried WITH values.
  // These checks read only the bound aggregate and leave the proof unchanged.
  const auto* aggregate = expr->constPtrCast<AggregateFunctionExpression>();
  const auto& aggregateName = aggregate->getFunction().name;
  if ((aggregateName != "SUM" && aggregateName != "MIN" && aggregateName != "MAX" &&
       aggregateName != "COUNT" && aggregateName != "AVG") ||
      aggregate->getNumChildren() != 1) return false;
  const bool stringExtremum = (aggregateName == "MIN" || aggregateName == "MAX") &&
      expr->getDataType().getLogicalTypeID() == LogicalTypeID::STRING;
  // Replacing repeated floating-point additions with a multiplication
  // changes their rounding, even for a single retained non-NULL value.
  const bool floatingAverage = aggregateName == "AVG" && !aggregate->isDistinct() &&
      expr->getDataType().getLogicalTypeID() == LogicalTypeID::DOUBLE &&
      (aggregate->getChild(0)->getDataType().getLogicalTypeID() == LogicalTypeID::INT64 ||
       aggregate->getChild(0)->getDataType().getLogicalTypeID() == LogicalTypeID::INT32) &&
      aggregate->getChild(0)->expressionType == ExpressionType::PROPERTY;
  if (expr->getDataType().getLogicalTypeID() != LogicalTypeID::INT64 &&
      !stringExtremum && !floatingAverage)
    return false;
  // A carried WITH aggregate is already a scalar input. Weighting its old
  // expression tree would resurrect variables that left the previous scope.
  for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts(); ++pi) {
    const auto* part = currentQuery_->getQueryPart(pi);
    for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci)
      if (part->getReadingClause(ci) == &matchClause &&
          carriedProjectionInputs(*part, currentQuery_).contains(expr.get())) return false;
  }
  // Existing physical edges can carry per-edge values or directional pairs.
  // A newly derived relation has one row per complete ordered endpoint group,
  // so its public COUNT(*) is the exact bag multiplicity of that group.
  if (indexInfo.getFillType() == FillEntryType::REL &&
      !hasOrderedDerivedRelEndpoints(indexInfo, clientContext)) return false;
  // The physical SUM operator currently drops its DISTINCT flag. Until its
  // execution contract is fixed, do not turn duplicate rows into a distinct
  // value set based only on the bound expression's flag.
  if (aggregateName == "SUM" && aggregate->isDistinct()) return false;
  // A scalar COUNT weight is a bag-inner-join rule. Keep OPTIONAL, recursive
  // and other reading boundaries on their existing independent paths.
  for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts(); ++pi) {
    const auto* part = currentQuery_->getQueryPart(pi);
    for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
      const auto* clause = part->getReadingClause(ci);
      if (clause->getClauseType() != ClauseType::MATCH ||
          clause->constPtrCast<BoundMatchClause>()->getMatchClauseType() != MatchClauseType::MATCH)
        return false;
    }
  }
  auto* collection = matchClause.getQueryGraphCollectionUnsafe();
  if (collection->getNumQueryGraphs() != 1) return false;
  for (const auto& relationship : collection->getQueryGraph(0)->getQueryRels())
    if (relationship->getRecursiveInfo() != nullptr) return false;
  const auto anchor = findAnchorInIndexIR(indexInfo);
  if (anchor >= indexIR.nodesInfo.size()) return false;
  const auto localAnchor = indexIR.nodesInfo[anchor].matchedIdx;
  if (localAnchor >= nodesIR.nodesInfo.size() ||
      nodesIR.nodesInfo[localAnchor].nodeLabels.size() != 1) return false;
  const auto operand = aggregate->getChild(0);
  // String extrema and counts depend on the same retained values/NULLs after
  // duplicate rows collapse. They need no arithmetic on the string itself.
  const bool safeOperand = floatingAverage || isTotalInt64RowExpression(operand) ||
      (aggregateName != "SUM" && isTotalStringRowExpression(operand));
  if (!safeOperand ||
      referencesRemovedPatternVariables(operand, nodesIR, localAnchor,
                                        retainedNodeUniqueNames, retainedRelUniqueNames)) return false;
  // completeKeyGroupInputsAreClosed treats a registered aggregate as proved.
  // Its operand must therefore independently pass coverage before registering
  // the aggregate; a scalar property on a deleted internal node is not enough.
  if (!validatePropertyCoverageForIndexRewrite(operand, nodesIR, indexInfo, indexIR,
          retainedNodeUniqueNames, retainedRelUniqueNames)) return false;
  const auto fill = getFillTableContext(indexInfo);
  if (!fill.has_value()) return false;
  for (size_t column = 0; column < indexInfo.getTargetColumns().size(); ++column) {
    const auto& name = indexInfo.getTargetColumns()[column];
    if ((!isPublicRowCount(indexInfo, column) &&
         !provesPublicIdentityRowCount(indexInfo, column, clientContext)) || !fill->entry->containsProperty(name) ||
        fill->entry->getProperty(name).getType().getLogicalTypeID() != LogicalTypeID::INT64) continue;
    PropertyRewriteTarget target;
    target.newPropertyName = name;
    target.countAggregateOperand = deepCopyShared(operand);
    if (indexInfo.getFillType() == FillEntryType::NODE) {
      target.newVarUniqueName = nodesIR.nodesInfo[localAnchor].uniqName;
      target.newVarRawName = nodesIR.nodesInfo[localAnchor].varName;
      if (target.newVarRawName.empty()) target.newVarRawName = target.newVarUniqueName;
      for (const auto& node : collection->getQueryGraph(0)->getQueryNodes())
        if (node->getUniqueName() == target.newVarUniqueName) target.targetNode = node;
      if (target.targetNode == nullptr) return false;
    }
    // relIndexRewrite binds every aggregate target to the retained or newly
    // synthesized relationship after its complete endpoint proof succeeds.
    propertyRewriteTargets[expr.get()] = std::move(target);
    return true;
  }
  return false;
}

bool RewriterV4::registerAggregateRewriteTargets(
    const std::shared_ptr<Expression>& expr, BoundMatchClause& matchClause,
    PatternIR& nodesIR, catalog::FillIndexAuxInfo& indexInfo,
    common::PatternIR& indexIR) {
  // Endpoint-set reads preserve the original DISTINCT expressions. Stored
  // AVG, COUNT or other values must not accidentally enter SUM/MAX lowering.
  if (aggregateEndpointPresenceOnlyCandidate) return false;
  // Entry test psi (paper Sec. 4) for a value aggregate in a mandatory MATCH
  // on an existing host needs a stored source row count; without one, hosts
  // whose eliminated pattern has no row would contribute the stored default.
  if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION &&
      matchClause.getMatchClauseType() == MatchClauseType::MATCH) {
    auto function =
        expr->constCast<AggregateFunctionExpression>().getFunction().name;
    std::transform(function.begin(), function.end(), function.begin(),
                   [](unsigned char ch) { return std::toupper(ch); });
    const bool valueAggregate = function == "SUM" || function == "MIN" ||
                                function == "MAX" || function == "AVG";
    const auto table = getFillTableContext(indexInfo);
    const fill::FillIndexDefinition definition(indexInfo);
    const bool existingHost =
        indexInfo.getFillType() == FillEntryType::NODE ||
        (table.has_value() &&
         definition.host(table->tableID) == fill::HostKind::ExistingRel);
    if (valueAggregate && existingHost &&
        (!table.has_value() ||
         definition.sourceRowCountColumn(table->entry).empty())) {
      VLOG(1) << "FILL value aggregate declined: no source row count for the "
                 "entry test: "
              << expr->getUniqueName();
      return false;
    }
  }
  IndexRewriteTemplateMatcher::AggRewriteTargetMap aggregateTargets;
  std::unordered_map<const Expression*, std::shared_ptr<Expression>> retainedFactors;
  bool averageFromSumAndRows = false;
  std::string averageCountColumn;
  // SUM(A * Z) = SUM(Z * I.sum_A) (paper Sec. 7, extension 2) for a NODE FILL
  // keyed on K that stores SUM(A), when Z reads no pattern variable the
  // rewrite removes. Every source row is a residual row (K and the retained
  // variables) times one private embedding; Z is fixed within the residual
  // row, so the residual row contributes Z * SUM(A) over its embeddings, and
  // an INT64 SUM distributes over the rows in the engine's wrapping
  // arithmetic. The product may have any number of factors: those reading
  // only retained variables form Z, the rest must form the stored A. Also
  // lets a value index follow a count index on another region of the same
  // key, whose rewrite leaves SUM(A * K.count) (Algorithm 1 ties keep the
  // legacy order).
  const auto matchRetainedFactorSum = [&]() -> bool {
    if (indexInfo.getFillType() != FillEntryType::NODE ||
        indexInfo.usesWorkloadCompatibility() || clientContext == nullptr ||
        binder == nullptr || currentQuery_ == nullptr ||
        matchClause.getMatchClauseType() != MatchClauseType::MATCH) return false;
    const auto& aggregate = expr->constCast<AggregateFunctionExpression>();
    if (aggregate.getFunction().name != "SUM" || aggregate.isDistinct() ||
        aggregate.getNumChildren() != 1 ||
        expr->getDataType().getLogicalTypeID() != LogicalTypeID::INT64) return false;
    expression_vector factors;
    collectProductFactors(aggregate.getChild(0), factors);
    if (factors.size() < 2) return false;
    // A carried WITH aggregate is already a scalar input of this part.
    for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts(); ++pi) {
      const auto* part = currentQuery_->getQueryPart(pi);
      for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci)
        if (part->getReadingClause(ci) == &matchClause &&
            carriedProjectionInputs(*part, currentQuery_).contains(expr.get())) return false;
    }
    const auto anchor = findAnchorInIndexIR(indexInfo);
    if (anchor >= indexIR.nodesInfo.size()) return false;
    const auto key = indexIR.nodesInfo[anchor].matchedIdx;
    if (key >= nodesIR.nodesInfo.size()) return false;
    // Retained: a node or relationship of this MATCH clause that the
    // embedding does not cover, or the key. Values carried through WITH
    // (aliases, or graph variables bound only in an earlier part) are not.
    std::unordered_set<std::string> clauseNodes, clauseRels;
    const auto* collection = matchClause.getQueryGraphCollection();
    for (uint32_t gi = 0; gi < collection->getNumQueryGraphs(); ++gi) {
      const auto* graph = collection->getQueryGraph(gi);
      for (const auto& node : graph->getQueryNodes()) clauseNodes.insert(node->getUniqueName());
      for (const auto& rel : graph->getQueryRels()) clauseRels.insert(rel->getUniqueName());
    }
    const auto retained = [&](const std::string& name) {
      if (clauseNodes.contains(name)) {
        const auto node = nodesIR.nodeUniqNameToPos.find(name);
        return node != nodesIR.nodeUniqNameToPos.end() &&
               (node->second == key || nodesIR.nodesInfo[node->second].matchedIdx == UINT64_MAX);
      }
      if (clauseRels.contains(name)) {
        const auto rel = nodesIR.relUniqueNameToPos.find(name);
        return rel != nodesIR.relUniqueNameToPos.end() &&
               nodesIR.relsInfo[rel->second].matchedIdx == UINT64_MAX;
      }
      return false;
    };
    expression_vector outside, inside;
    for (const auto& factor : factors)
      (isTotalInt64RowExpression(factor) && readsOnlyRetained(factor, retained) ? outside : inside)
          .push_back(factor);
    if (outside.empty() || inside.empty()) return false;
    const auto multiply = [&](const expression_vector& terms) {
      auto product = terms[0];
      for (size_t i = 1; i < terms.size(); ++i)
        product = binder->getExpressionBinder()->bindScalarFunctionExpression(
            expression_vector{product, terms[i]}, "*");
      return product;
    };
    const auto operand = multiply(inside);
    if (operand->getDataType().getLogicalTypeID() != LogicalTypeID::INT64) return false;
    const auto sum = makeInt64Sum(operand, expr->getUniqueName() + "_retained_factor_operand",
                                  *clientContext);
    IndexRewriteTemplateMatcher::AggRewriteTargetMap targets;
    if (!IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
            sum, indexInfo, nodesIR, indexIR, targets)) return false;
    const auto column = targets.find(sum.get());
    if (column == targets.end()) return false;
    aggregateTargets.emplace(expr.get(), column->second);
    retainedFactors.emplace(expr.get(), multiply(outside));
    return true;
  };
  if (expr->expressionType == ExpressionType::FUNCTION &&
      std::none_of(indexInfo.indexColumnInfos.begin(), indexInfo.indexColumnInfos.end(),
          [](const auto& column) {
            return column && column->columnType ==
                IndexColumnType::REL_COMPUATION_WITH_AGGREGATION;
          })) {
    // Scalar wrappers have no direct FILL target in this catalog entry.
    // The original matcher returns success with no targets in this case.
    return true;
  }
  if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    const auto& aggregate = expr->constCast<AggregateFunctionExpression>();
    if (aggregate.getFunction().name == "AVG") {
      // A preceding DISTINCT vertex scan contributes each carrier key once.
      // It does not multiply the following complete FILL source bag. Keep
      // other multi-part inputs out until their row multiplicity is proved.
      const auto uniqueAnchorPrefix = [&]() {
        if (currentQuery_ == nullptr || currentQuery_->getNumQueryParts() != 2 ||
            indexInfo.getFillType() != FillEntryType::NODE) return false;
        const auto* prefix = currentQuery_->getQueryPart(0);
        const auto* input = currentQuery_->getQueryPart(1);
        if (prefix->hasUpdatingClause() || prefix->hasProjectionBodyPredicate() ||
            prefix->getNumReadingClause() != 1 || !prefix->hasProjectionBody() ||
            input->getNumReadingClause() != 1 ||
            input->getReadingClause(0) != &matchClause ||
            prefix->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
          return false;
        const auto* body = prefix->getProjectionBody();
        const auto projected = body->getProjectionExpressions();
        if (!body->isDistinct() || projected.size() != 1 ||
            body->hasAggregateExpressions() || body->hasOrderByExpressions() ||
            body->hasSkipOrLimit() ||
            !ExpressionUtil::isNodePattern(*projected.front())) return false;
        const auto& scan = prefix->getReadingClause(0)->constCast<BoundMatchClause>();
        if (scan.getMatchClauseType() != MatchClauseType::MATCH || scan.hasHint() ||
            scan.hasPredicate() ||
            scan.getQueryGraphCollection()->getNumQueryGraphs() != 1) return false;
        const auto* graph = scan.getQueryGraphCollection()->getQueryGraph(0);
        const auto table = getFillTableContext(indexInfo);
        return table.has_value() && graph->getNumQueryNodes() == 1 &&
            graph->getNumQueryRels() == 0 &&
            graph->getQueryNode(0)->getNumEntries() == 1 &&
            graph->getQueryNode(0)->getSingleEntry()->getTableID() == table->tableID &&
            projected.front()->getUniqueName() ==
                graph->getQueryNode(0)->getUniqueName();
      };
      // AVG needs SUM(A) / COUNT(A) when A may be NULL. A derived
      // relationship also has an exact ordered endpoint group, so the same
      // proof applies when its complete source pattern is covered.
      const bool supportedOperand = aggregate.getNumChildren() == 1 && [&] {
        const auto type = aggregate.getChild(0)->getDataType().getLogicalTypeID();
        return type == LogicalTypeID::DOUBLE || type == LogicalTypeID::INT64 ||
            type == LogicalTypeID::INT32;
      }();
      if (aggregate.isDistinct() || aggregate.getNumChildren() != 1 ||
          expr->getDataType().getLogicalTypeID() != LogicalTypeID::DOUBLE ||
          !supportedOperand ||
          !stableAverageOperand(aggregate.getChild(0)) ||
          (indexInfo.getFillType() != FillEntryType::NODE &&
           !hasOrderedDerivedRelEndpoints(indexInfo, clientContext)) ||
          indexInfo.usesWorkloadCompatibility() || !completeAggregateInputIsClosed ||
          currentQuery_ == nullptr ||
          (currentQuery_->getNumQueryParts() != 1 && !uniqueAnchorPrefix()) ||
          nodesIR.nodesInfo.size() != indexIR.nodesInfo.size() ||
          nodesIR.relsInfo.size() != indexIR.relsInfo.size()) return false;
      const auto table = getFillTableContext(indexInfo);
      if (!table.has_value()) return false;
      const auto rows = fill::FillIndexDefinition(indexInfo).sourceRowCountColumn(table->entry);
      if (rows.empty() || !table->entry->containsProperty(rows) ||
          table->entry->getProperty(rows).getType().getLogicalTypeID() !=
              LogicalTypeID::INT64) return false;
      const auto operand = aggregate.getChild(0);
      auto count = makeValueAggregateExpression(clientContext, deepCopyShared(operand),
          "", "COUNT(" + operand->getParsedName() + ")",
          aggregate.getRawNameVariables(), "COUNT");
      IndexRewriteTemplateMatcher::AggRewriteTargetMap countTargets;
      if (IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
              count, indexInfo, nodesIR, indexIR, countTargets)) {
        const auto found = countTargets.find(count.get());
        if (found != countTargets.end() &&
            found->second < indexInfo.getTargetColumns().size()) {
          const auto& name = indexInfo.getTargetColumns()[found->second];
          if (!name.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) &&
              !name.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX))
            averageCountColumn = name;
        }
      }
      // The current non-optional AVG executor divides by source row count,
      // including rows whose property reads as the type's default value.
      // Preserve that observable result when a public COUNT(*) is available.
      if (averageCountColumn.empty()) {
        for (size_t column = 0; column < indexInfo.getTargetColumns().size(); ++column) {
          const auto& name = indexInfo.getTargetColumns()[column];
          if (isPublicRowCount(indexInfo, column) && table->entry->containsProperty(name) &&
              table->entry->getProperty(name).getType().getLogicalTypeID() ==
                  LogicalTypeID::INT64) {
            averageCountColumn = name;
            break;
          }
        }
      }
      if (averageCountColumn.empty()) return false;
      if (!table->entry->containsProperty(averageCountColumn) ||
          table->entry->getProperty(averageCountColumn).getType().getLogicalTypeID() !=
              LogicalTypeID::INT64) return false;
      auto sum = makeValueAggregateExpression(clientContext, deepCopyShared(operand), "",
          "SUM(" + operand->getParsedName() + ")", aggregate.getRawNameVariables(), "SUM");
      IndexRewriteTemplateMatcher::AggRewriteTargetMap sumTargets;
      if (!IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
              sum, indexInfo, nodesIR, indexIR, sumTargets) ||
          !sumTargets.contains(sum.get())) return false;
      aggregateTargets.emplace(expr.get(), sumTargets.at(sum.get()));
      averageFromSumAndRows = true;
    } else {
    const auto canonicalPairCount = completePairDistinctCountCandidate
        ? canonicalSingleEdgePairCountColumn(*expr, indexInfo, indexIR,
                                             nodesIR, matchClause, clientContext)
        : std::nullopt;
    if (canonicalPairCount) {
      aggregateTargets.emplace(expr.get(), *canonicalPairCount);
    } else if ([&]() {
      if (aggregateTemplateDeclines.contains(expr.get())) return true;
      if (IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
              expr, indexInfo, nodesIR, indexIR, aggregateTargets)) return false;
      aggregateTargets.clear();
      if (matchRetainedFactorSum()) return false;
      aggregateTemplateDeclines.insert(expr.get());
      return true;
    }()) {
      // Every graph identity in a successful mandatory MATCH row is non-null.
      // For OPTIONAL, only a newly introduced non-key identity contributes
      // zero on the padded row. Earlier bound keys remain non-null when the
      // optional pattern fails and cannot use this row-count substitution.
      // Only public COUNT(*) outputs are eligible, never private state for
      // another aggregate, nullable properties or DISTINCT identities.
      const auto& aggregate = expr->constCast<AggregateFunctionExpression>();
      if (aggregate.getFunction().name != "COUNT" || aggregate.isDistinct() ||
          aggregate.getNumChildren() != 1) return false;
      const auto& child = aggregate.getChild(0);
      if (child == nullptr || child->expressionType != ExpressionType::PATTERN)
        return false;
      const auto node = nodesIR.nodeUniqNameToPos.find(child->getUniqueName());
      const auto rel = nodesIR.relUniqueNameToPos.find(child->getUniqueName());
      // A mandatory row also makes identities in the residual graph non-null.
      // COUNT of such an outside identity counts each materialized source row,
      // so the stored COUNT(*) is its multiplicity weight. OPTIONAL requires
      // the counted identity to belong to the replaced, null-extended region.
      if (node == nodesIR.nodeUniqNameToPos.end() &&
          rel == nodesIR.relUniqueNameToPos.end()) return false;
      const bool countedInside =
          (node != nodesIR.nodeUniqNameToPos.end() &&
           nodesIR.nodesInfo[node->second].matchedIdx != UINT64_MAX) ||
          (rel != nodesIR.relUniqueNameToPos.end() &&
           nodesIR.relsInfo[rel->second].matchedIdx != UINT64_MAX);
      bool mandatoryNodeCount = indexInfo.getFillType() == FillEntryType::NODE &&
          !indexInfo.usesWorkloadCompatibility() &&
          matchClause.getMatchClauseType() == MatchClauseType::MATCH;
      if (mandatoryNodeCount) {
        const auto table = getFillTableContext(indexInfo);
        bool publicInt64Count = false;
        for (size_t i = 0; table.has_value() && i < indexInfo.getTargetColumns().size(); ++i) {
          const auto& name = indexInfo.getTargetColumns()[i];
          publicInt64Count |= isPublicRowCount(indexInfo, i) &&
              table->entry->containsProperty(name) &&
              table->entry->getProperty(name).getType().getLogicalTypeID() == LogicalTypeID::INT64;
        }
        mandatoryNodeCount = publicInt64Count;
      }
      if (!countedInside && !mandatoryNodeCount) {
        // A grouped query has no row on empty input. A global COUNT has a
        // zero row instead, and needs a separate SUM-on-empty proof.
        if (!hasOrderedDerivedRelEndpoints(indexInfo, clientContext) ||
            !provesAggregateEndpointSetSourceCached(indexInfo)) return false;
        bool grouped = false;
        if (currentQuery_ != nullptr)
          for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts(); ++pi) {
            const auto* part = currentQuery_->getQueryPart(pi);
            for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci)
              if (part->getReadingClause(ci) == &matchClause)
                grouped = part->hasProjectionBody() &&
                    !part->getProjectionBody()->getGroupByExpressions().empty() &&
                    completeKeyGroupInputsAreClosed(indexInfo, indexIR, nodesIR,
                        matchClause, *part, currentQuery_);
          }
        if (!grouped) return false;
      }
      if (matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH) {
        if (!countedInside) return false;
        // Keep this proof local to a complete optional source at the end of
        // its reading part. A following clause could consume a hidden node;
        // a wrapper can supply bindings not represented in this query.
        if (currentQuery_ == nullptr || !completeAggregateInputIsClosed ||
            nodesIR.nodesInfo.size() != indexIR.nodesInfo.size() ||
            nodesIR.relsInfo.size() != indexIR.relsInfo.size()) return false;
        if (node != nodesIR.nodeUniqNameToPos.end()) {
          const auto matchedNode = nodesIR.nodesInfo[node->second].matchedIdx;
          if (matchedNode >= indexIR.nodesInfo.size()) return false;
          if (indexInfo.getFillType() == FillEntryType::NODE &&
              matchedNode == findAnchorInIndexIR(indexInfo)) return false;
          if (indexInfo.getFillType() == FillEntryType::REL) {
            if (indexInfo.getSrcNodeUniqueName().empty() ||
                indexInfo.getDstNodeUniqueName().empty() ||
                indexIR.nodesInfo[matchedNode].uniqName == indexInfo.getSrcNodeUniqueName() ||
                indexIR.nodesInfo[matchedNode].uniqName == indexInfo.getDstNodeUniqueName()) return false;
          }
        }
        bool foundBoundary = false;
        for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts() && !foundBoundary; ++pi) {
          const auto* part = currentQuery_->getQueryPart(pi);
          for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
            const auto* clause = part->getReadingClause(ci);
            if (clause == &matchClause) {
              // SUM over no input is NULL, unlike COUNT's zero. Nonempty
              // grouping preserves the original empty-input row contract.
              if (ci + 1 != part->getNumReadingClause() || !part->hasProjectionBody() ||
                  part->getProjectionBody()->getGroupByExpressions().empty()) return false;
              foundBoundary = true;
              break;
            }
            // An UNWIND only binds its output variable; it cannot bind the
            // counted identity unless it is that variable (BI13: UNWIND
            // zombies AS zombie before the OPTIONAL like count).
            if (clause->getClauseType() == ClauseType::UNWIND) {
              if (clause->constCast<BoundUnwindClause>().getOutExpr()->getUniqueName() ==
                  child->getUniqueName()) return false;
              continue;
            }
            if (clause->getClauseType() != ClauseType::MATCH) return false;
            const auto* collection = clause->constCast<BoundMatchClause>().getQueryGraphCollection();
            for (uint32_t gi = 0; gi < collection->getNumQueryGraphs(); ++gi) {
              const auto* graph = collection->getQueryGraph(gi);
              if (graph->containsQueryNode(child->getUniqueName()) ||
                  graph->containsQueryRel(child->getUniqueName())) return false;
            }
          }
        }
        if (!foundBoundary) return false;
      } else if (matchClause.getMatchClauseType() != MatchClauseType::MATCH) {
        return false;
      }
      aggregateTargets.clear();
      for (size_t i = 0; i < indexInfo.indexColumnInfos.size() &&
                         i < indexInfo.targetColumns.size(); ++i) {
        if (indexInfo.targetColumns[i].starts_with(
                InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
            indexInfo.targetColumns[i].starts_with(
                InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) continue;
        const auto& column = indexInfo.indexColumnInfos[i];
        std::string spelling;
        if (column->columnType == IndexColumnType::NODE_AGGREGATE) {
          spelling = static_cast<const NodeAggregationIndexColnumInfo&>(*column).nameTemplate;
        } else if (column->columnType == IndexColumnType::REL_AGGREGATE) {
          spelling = static_cast<const RelIndexColnumInfo&>(*column).nameTemplate;
        }
        std::erase_if(spelling, [](unsigned char ch) { return std::isspace(ch); });
        std::transform(spelling.begin(), spelling.end(), spelling.begin(),
                       [](unsigned char ch) { return std::toupper(ch); });
        if (spelling == "COUNT(*)") {
          aggregateTargets.emplace(expr.get(), i);
          break;
        }
      }
      if (aggregateTargets.empty()) return false;
    }
    }
  } else {
    auto* scalarFuncExpr = expr->ptrCast<ScalarFunctionExpression>();
    if (scalarFuncExpr == nullptr ||
        !IndexRewriteTemplateMatcher::validateTemplatesForIndexRewrite(
            scalarFuncExpr, indexInfo, nodesIR, indexIR, aggregateTargets)) {
      return false;
    }
  }

  if (aggregateTargets.empty()) {
    return true;
  }

  PropertyRewriteTarget target;
  if (indexInfo.fillType == FillEntryType::NODE) {
    auto anchorIdx = findAnchorInIndexIR(indexInfo);
    auto matchedQueryIdx = indexIR.nodesInfo[anchorIdx].matchedIdx;
    if (matchedQueryIdx == UINT64_MAX ||
        matchedQueryIdx >= nodesIR.nodesInfo.size()) {
      return false;
    }
    target.newVarUniqueName = nodesIR.nodesInfo[matchedQueryIdx].uniqName;
    target.newVarRawName = nodesIR.nodesInfo[matchedQueryIdx].varName;
    auto* patternGraph =
        matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
    for (const auto& node : patternGraph->getQueryNodes()) {
      if (node != nullptr &&
          node->getUniqueName() == target.newVarUniqueName) {
        target.targetNode = node;
        break;
      }
    }
  } else {
    auto* patternGraph =
        matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
    auto* catalog = clientContext->getCatalog();
    auto* transaction = clientContext->getTransaction();
    for (auto& rel : patternGraph->getQueryRels()) {
      if (tableLabel(rel->getSingleEntry(), relLabels) ==
          indexInfo.getTableName()) {
        target.newVarUniqueName = rel->getUniqueName();
        target.newVarRawName = rel->getVariableName();
        break;
      }
    }
  }

  if (target.newVarRawName.empty() && indexInfo.fillType == FillEntryType::NODE) {
    // Anonymous query nodes still have a unique bound identity. The property
    // expression resolves through that identity; its printable name need not
    // come from a user-written alias.
    if (target.newVarUniqueName.empty()) return false;
    target.newVarRawName = target.newVarUniqueName;
  }
  if (target.newVarRawName.empty() && indexInfo.fillType == FillEntryType::REL) {
    for (const auto& [exprPtr, _] : aggregateTargets) {
      if (exprPtr == nullptr ||
          exprPtr->expressionType != ExpressionType::AGGREGATE_FUNCTION) {
        return false;
      }
      auto* aggExpr = exprPtr->constPtrCast<AggregateFunctionExpression>();
      if (aggExpr == nullptr) {
        return false;
      }
      auto functionName = aggExpr->getFunction().name;
      std::transform(functionName.begin(), functionName.end(),
                     functionName.begin(), [](unsigned char c) {
                       return static_cast<char>(std::toupper(c));
                     });
      if (functionName != "COUNT" && functionName != "COUNT_STAR" &&
          functionName != "SUM" &&
          !(functionName == "AVG" && averageFromSumAndRows &&
            hasOrderedDerivedRelEndpoints(indexInfo, clientContext))) {
        return false;
      }
    }
  }

  for (const auto& [exprPtr, indexColPos] : aggregateTargets) {
    if (exprPtr == nullptr) {
      continue;
    }
    if (indexColPos >= indexInfo.targetColumns.size()) {
      return false;
    }
    auto targetForExpr = target;
    targetForExpr.newPropertyName = indexInfo.targetColumns[indexColPos];
    targetForExpr.completePairDistinctCount = completePairDistinctCountCandidate;
    targetForExpr.averageFromSumAndRows = averageFromSumAndRows;
    targetForExpr.averageCountColumn = averageCountColumn;
    if (const auto factor = retainedFactors.find(exprPtr); factor != retainedFactors.end())
      targetForExpr.retainedFactor = deepCopyShared(factor->second);
    if (indexInfo.fillType == FillEntryType::REL &&
        !indexInfo.isFillUndirectedRel() &&
        indexInfo.getSrcTableId() == indexInfo.getDstTableId()) {
      auto* tableEntry = catalog::resolveFillTargetTable(indexInfo, *clientContext);
      if (tableEntry != nullptr) {
        if (auto columns = directionAwareCounterpartColumns(
                *tableEntry, targetForExpr.newPropertyName);
            columns.has_value()) {
          const auto matchedForwardColumn =
              targetForExpr.newPropertyName == columns->first;
          targetForExpr.forwardPropertyName = matchedForwardColumn
                                                  ? columns->first
                                                  : columns->second;
          targetForExpr.reversePropertyName = matchedForwardColumn
                                                  ? columns->second
                                                  : columns->first;
          targetForExpr.directionAwareSameLabelRel = true;
          if (auto split = splitFillAnchorRelationship(
                  indexIR, indexInfo, clientContext->getCatalog(),
                  clientContext->getTransaction(), relLabels);
              split.has_value() &&
              split->anchorRelPos < indexIR.relsInfo.size()) {
            const auto& anchor = indexIR.relsInfo[split->anchorRelPos];
            const auto matchedSrc = anchor.srcNodeIdx < indexIR.nodesInfo.size()
                                        ? indexIR.nodesInfo[anchor.srcNodeIdx]
                                              .matchedIdx
                                        : UINT64_MAX;
            if (matchedSrc < nodesIR.nodesInfo.size()) {
              targetForExpr.directionReferenceNodeUniqueName =
                  nodesIR.nodesInfo[matchedSrc].uniqName;
              targetForExpr.directionReferenceNodeRawName =
                  nodesIR.nodesInfo[matchedSrc].varName;
            }
          }
        }
      }
    }
    propertyRewriteTargets[exprPtr] = std::move(targetForExpr);
  }
  return true;
}

}  // namespace binder
}  // namespace neug
