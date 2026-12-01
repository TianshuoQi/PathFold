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
#include "neug/fill/schema_facts.h"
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

static bool requiresCompleteAggregateRead(const FillIndexAuxInfo& info,
                                         main::ClientContext* context) {
  bool hasSum = false;
  for (const auto& column : info.getIndexColumnInfos()) {
    // Full-source values may include OPTIONAL clauses and staged finalizers.
    // Their merged PatternIR is dependency metadata, not an additive local
    // MATCH contract. Only complete-source/group proofs may consume them.
    if (column->columnType == IndexColumnType::SOURCE_QUERY_VALUE ||
        (info.requiresSourceRecompute() &&
         column->columnType == IndexColumnType::REL_COMPUATION_WITH_AGGREGATION))
      return true;
    std::string function, spelling;
    if (column->columnType == IndexColumnType::NODE_AGGREGATE) {
      const auto& aggregate = static_cast<const NodeAggregationIndexColnumInfo&>(*column);
      function = aggregate.aggregateFuncName;
      spelling = aggregate.nameTemplate;
    } else if (column->columnType == IndexColumnType::REL_AGGREGATE) {
      const auto& aggregate = static_cast<const RelIndexColnumInfo&>(*column);
      function = aggregate.aggregateFuncName;
      spelling = aggregate.nameTemplate;
    } else {
      continue;
    }
    for (auto* value : {&function, &spelling})
      std::transform(value->begin(), value->end(), value->begin(),
                     [](unsigned char c) { return std::toupper(c); });
    if (spelling.find("DISTINCT") != std::string::npos ||
        (!function.empty() && function != "COUNT" && function != "COUNT_STAR" && function != "SUM") ||
        (function.empty() && (spelling.find("AVG(") != std::string::npos ||
                             spelling.find("MIN(") != std::string::npos ||
                             spelling.find("MAX(") != std::string::npos))) return true;
    hasSum |= function == "SUM" || spelling.find("SUM(") != std::string::npos;
  }
  if (!hasSum) return false;
  // A derived relationship stores a disjoint aggregate group per ordered
  // endpoint pair. SUM may roll those groups up; normal floating aggregation
  // tolerance applies, just as with parallel SUM execution. The remaining
  // coverage checks must replace every aggregate and preserve all join keys.
  if (info.getFillType() == FillEntryType::REL &&
      !info.usesWorkloadCompatibility() && info.getTableUniqName().empty() &&
      !info.getSrcNodeUniqueName().empty() && !info.getDstNodeUniqueName().empty()) return false;
  // A public exact row count lets the mandatory join rule weight residual
  // aggregates. SUM is additive over these disjoint anchor groups; floating
  // results use the same tolerance as ordinary reordered SUM execution.
  if (info.getFillType() == FillEntryType::NODE && !info.usesWorkloadCompatibility())
    for (size_t column = 0; column < info.getTargetColumns().size(); ++column)
      if (provesPublicIdentityRowCount(info, column, context)) return false;
  const auto* table = catalog::resolveFillTargetTable(info, *context);
  if (table == nullptr) return true;
  for (const auto& name : info.getTargetColumns()) {
    if (!table->containsProperty(name)) continue;
    const auto type = table->getProperty(name).getType().getLogicalTypeID();
    if (type == LogicalTypeID::FLOAT || type == LogicalTypeID::DOUBLE) return true;
  }
  return false;
}

static bool validateRetainedVariablesForRelIndexRewrite(
    const std::shared_ptr<Expression>& expr, PatternIR& nodesIR,
    const std::unordered_set<std::string>* retainedRelUniqueNames) {
  auto varNames = collectDependentVarNames(expr);
  if (varNames.empty()) {
    return true;
  }

  for (const auto& [relUniqueName, relPos] : nodesIR.relUniqueNameToPos) {
    // The query may keep an unmatched edge beside the materialized source.
    // Its identity and properties are still evaluated on the original edge.
    if (relPos >= nodesIR.relsInfo.size()) return false;
    if (nodesIR.relsInfo[relPos].matchedIdx == UINT64_MAX) continue;
    if (varNames.contains(relUniqueName)) {
      if (retainedRelUniqueNames != nullptr &&
          retainedRelUniqueNames->contains(relUniqueName)) {
        continue;
      }
      return false;
    }
  }
  return true;
}

static bool needsDirectedSameLabelRelAnchor(
    BoundMatchClause& matchClause, const catalog::FillIndexAuxInfo& indexInfo) {
  return indexInfo.getFillType() == FillEntryType::REL &&
         !indexInfo.isFillUndirectedRel() &&
         indexInfo.getSrcTableId() == indexInfo.getDstTableId() &&
         matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH;
}

// Property-free endpoint projections use the compatibility catalog format,
// but this exact source has no flattened aggregate or scope boundary. Prove
// its full typed graph, ordered output keys and predicates before allowing the
// residual-correlation helper to inspect this otherwise rejected format.
static bool provesSingleStageEndpointSetSource(
    const FillIndexAuxInfo& info, main::ClientContext& context) {
  if (!hasEndpointSetContract(info) || !info.getTargetColumns().empty() ||
      !info.getIndexColumnInfos().empty() || info.isStagedPipeline() ||
      !hasOrderedDerivedRelEndpoints(info, &context)) return false;
  try {
    const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
    if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY) return false;
    Binder sourceBinder(&context);
    sourceBinder.setAllowIndexRewrite(false);
    const auto bound = sourceBinder.bind(*parsed[0]);
    const auto& regular = bound->constCast<BoundRegularQuery>();
    if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
        !regular.getPreQueryExprs().empty() || regular.getPostSingleQuery()) return false;
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() != 1) return false;
    const auto* part = query->getQueryPart(0);
    if (part->hasUpdatingClause() || !part->hasProjectionBody() ||
        part->hasProjectionBodyPredicate() || part->getNumReadingClause() != 1 ||
        part->getReadingClause(0)->getClauseType() != ClauseType::MATCH) return false;
    const auto& match = part->getReadingClause(0)->constCast<BoundMatchClause>();
    const auto* collection = match.getQueryGraphCollection();
    if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
        collection->getNumQueryGraphs() != 1) return false;
    const auto* graph = collection->getQueryGraph(0);
    auto source = convertGraphPatternToIR(*graph);
    auto definition = info.getPatternIR();
    if (source.relsInfo.empty() || source.nodesInfo.size() != definition.nodesInfo.size() ||
        source.relsInfo.size() != definition.relsInfo.size() ||
        std::any_of(source.relsInfo.begin(), source.relsInfo.end(), [](const auto& rel) {
          return rel.relType != QueryRelType::NON_RECURSIVE;
        })) return false;
    const auto* body = part->getProjectionBody();
    const auto values = body->getProjectionExpressions();
    if (!body->isDistinct() || body->hasAggregateExpressions() ||
        body->hasOrderByExpressions() || body->hasSkipOrLimit() || values.size() != 2) return false;
    std::vector<std::string> ordered;
    for (size_t i = 0; i < 2; ++i) {
      const auto table = i == 0 ? info.getSrcTableId() : info.getDstTableId();
      std::string uid;
      if (values[i]->expressionType == ExpressionType::PATTERN &&
          values[i]->getDataType().getLogicalTypeID() == LogicalTypeID::NODE)
        uid = values[i]->getUniqueName();
      else if (values[i]->expressionType == ExpressionType::PROPERTY) {
        const auto& key = values[i]->constCast<PropertyExpression>();
        if (!key.isSingleLabel() || !key.isPrimaryKey(table)) return false;
        uid = key.getVariableName();
      } else return false;
      if (!graph->containsQueryNode(uid) || graph->getQueryNode(uid)->getTableIDsSet() !=
              std::unordered_set<table_id_t>{table}) return false;
      ordered.push_back(uid);
    }
    if (ordered[0] == ordered[1]) return false;
    const auto [matched, ignored] = PatternIR::findMatch(source, definition, "endpoint-set-source", [&] {
      for (size_t i = 0; i < 2; ++i) {
        const auto& key = i == 0 ? info.getSrcNodeUniqueName() : info.getDstNodeUniqueName();
        const auto pos = definition.nodeUniqNameToPos.find(key);
        if (pos == definition.nodeUniqNameToPos.end() ||
            definition.nodesInfo[pos->second].matchedIdx != source.nodeUniqNameToPos.at(ordered[i]))
          return false;
      }
      for (const auto& rel : definition.relsInfo)
        if (rel.matchedIdx >= source.relsInfo.size() ||
            rel.edgeType != source.relsInfo[rel.matchedIdx].edgeType) return false;
      std::multiset<std::string> actual, expected;
      for (const auto& predicate : match.getConjunctivePredicates()) {
        const auto key = canonicalizePredicateForMatchedIndex(*predicate, source, definition);
        if (key.empty()) return false;
        actual.insert(key);
      }
      for (const auto& predicate : info.getPredicateTemplates())
        if (predicate != ENDPOINT_SET_CONTRACT) expected.insert(predicate);
      return actual == expected;
    });
    (void)ignored;
    return matched;
  } catch (const std::exception&) {
    return false;
  }
}

// A private witness COUNT maintains a NODE existence flag. It does not make
// that flag a public bag weight. Rebind the exact source to prove a set of
// typed carrier keys, separately from the set-consuming query proof below.
static bool provesNodePresenceSetSource(const FillIndexAuxInfo& info,
                                        main::ClientContext& context) {
  if (info.getFillType() != FillEntryType::NODE ||
      info.usesWorkloadCompatibility() ||
      info.getAggregateForm() != FillAggregateForm::CANONICAL_BASE ||
      info.getSourceQuery().empty() || info.getPresenceColumns().empty() ||
      info.getRowCountColumn().empty() ||
      !info.getRowCountColumn().starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX))
    return false;
  auto* table = catalog::resolveFillTargetTable(info, context);
  if (table == nullptr || table->getType() != CatalogEntryType::NODE_TABLE_ENTRY)
    return false;
  const auto& columns = info.getIndexColumnInfos();
  const auto& targets = info.getTargetColumns();
  if (columns.size() != 1 || columns[0] == nullptr ||
      columns[0]->columnType != IndexColumnType::NODE_AGGREGATE ||
      targets.size() != 1 + info.getPresenceColumns().size() ||
      targets.front() != info.getRowCountColumn()) return false;
  const auto& count = static_cast<const NodeAggregationIndexColnumInfo&>(*columns[0]);
  if (count.aggregateFuncName != "COUNT" || count.nameTemplate != "COUNT(*)")
    return false;
  for (size_t i = 0; i < info.getPresenceColumns().size(); ++i) {
    const auto& name = info.getPresenceColumns()[i];
    if (targets[i + 1] != name || !table->containsProperty(name)) return false;
    const auto& property = table->getProperty(name);
    if (property.getType().getLogicalTypeID() != LogicalTypeID::BOOL ||
        property.defaultExpr == nullptr ||
        property.defaultExpr->getExpressionType() != ExpressionType::LITERAL)
      return false;
    const auto value = property.defaultExpr->constCast<parser::ParsedLiteralExpression>().getValue();
    // Omitted primitive BOOL defaults are false in graph storage. An explicit
    // true default would admit anchors with no source group and is unsafe.
    if (!value.isNull() && (value.getDataType().getLogicalTypeID() != LogicalTypeID::BOOL ||
                            value.getValue<bool>())) return false;
  }
  try {
    const auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
    if (parsed.size() != 1 || parsed[0]->getStatementType() != StatementType::QUERY)
      return false;
    Binder sourceBinder(&context);
    sourceBinder.setAllowIndexRewrite(false);
    std::unique_ptr<BoundBaseScanSource> source = std::make_unique<BoundQueryScanSource>(
        sourceBinder.bind(*parsed[0]), BoundQueryScanSourceInfo({}));
    // This existing proof may collapse a typed identity DISTINCT followed by
    // exact LABEL dispatch; it never groups equal scalar IDs across labels.
    normalizeFillAggregateProjection(source, table, &context);
    const auto& regular = source->constCast<BoundQueryScanSource>()
                              .statement->constCast<BoundRegularQuery>();
    if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
        regular.getPostSingleQuery()) return false;
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() != 1) return false;
    const auto* part = query->getQueryPart(0);
    if (part->hasUpdatingClause() || !part->hasProjectionBody() ||
        part->hasProjectionBodyPredicate() || part->getNumReadingClause() != 1)
      return false;
    const auto* clause = part->getReadingClause(0);
    if (clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& match = clause->constCast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint()) return false;
    const auto relationships = match.getQueryGraphCollection()->getQueryRels();
    if (relationships.empty() || std::any_of(relationships.begin(), relationships.end(),
            [](const auto& rel) { return rel->isRecursive(); })) return false;
    const auto* body = part->getProjectionBody();
    if (!body->isDistinct() || body->hasAggregateExpressions() ||
        body->hasOrderByExpressions() || body->hasSkipOrLimit()) return false;
    const auto values = query->getStatementResult()->getColumns();
    if (values.size() != 1 + info.getPresenceColumns().size() ||
        values[0]->expressionType != ExpressionType::PROPERTY) return false;
    const auto& key = values[0]->constCast<PropertyExpression>();
    if (!key.isSingleLabel() || !key.isPrimaryKey(table->getTableID())) return false;
    bool typedAnchor = false;
    for (const auto& node : match.getQueryGraphCollection()->getQueryNodes())
      if (node->getUniqueName() == key.getVariableName())
        typedAnchor = node->getTableIDsSet() == std::unordered_set<table_id_t>{table->getTableID()};
    if (!typedAnchor) return false;
    return std::all_of(values.begin() + 1, values.end(), [](const auto& value) {
      if (value->expressionType != ExpressionType::LITERAL ||
          value->getDataType().getLogicalTypeID() != LogicalTypeID::BOOL) return false;
      const auto& literal = value->template constCast<LiteralExpression>().getValue();
      return !literal.isNull() && literal.template getValue<bool>();
    });
  } catch (const std::exception&) {
    return false;
  }
}

// Removing duplicate witnesses is sound only before a proved set-consuming
// projection. Every observable value must depend on retained keys or on the
// untouched outer graph; neither hidden identities nor row-volatile functions
// can survive the substitution.
static bool provesEndpointSetConsumer(
    const FillIndexAuxInfo& info, const PatternIR& matchedIndex,
    const PatternIR& queryIR, const BoundMatchClause& match,
    const NormalizedQueryPart& part, main::ClientContext* context,
    bool allowStoredValues = false, bool allowRecursive = false,
    const NormalizedSingleQuery* wholeQuery = nullptr,
    bool nodePresence = false, bool provedSingleStageEndpointSetSource = false) {
  const bool optional = match.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH;
  if ((nodePresence ? (info.getFillType() != FillEntryType::NODE || optional ||
                       match.hasHint() || part.hasUpdatingClause()) :
        (info.getFillType() != FillEntryType::REL ||
         (!info.getTargetColumns().empty() && !allowStoredValues) ||
         !hasOrderedDerivedRelEndpoints(info, context))) ||
      (!optional && match.getMatchClauseType() != MatchClauseType::MATCH) ||
      !part.hasProjectionBody() || wholeQuery == nullptr) return false;
  const auto* body = part.getProjectionBody();
  const auto countDistinct = [](const Expression& expression) {
    if (expression.expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
    const auto& aggregate = expression.constCast<AggregateFunctionExpression>();
    return aggregate.isDistinct() && aggregate.getFunction().name == "COUNT" &&
        aggregate.getNumChildren() == 1;
  };
  const auto aggregates = body->getAggregateExpressions();
  const auto setConsumer = [&](const NormalizedQueryPart& candidate) {
    if (!candidate.hasProjectionBody() || candidate.hasUpdatingClause()) return false;
    const auto* projection = candidate.getProjectionBody();
    const auto values = projection->getAggregateExpressions();
    return values.empty() ? projection->isDistinct() :
        std::all_of(values.begin(), values.end(),
                    [&](const auto& value) { return countDistinct(*value); });
  };
  std::vector<const NormalizedQueryPart*> checkedParts{&part};
  if (!setConsumer(part)) {
    // Recursive endpoint sets may cross deterministic MATCH/filter/projection
    // stages until DISTINCT consumes path multiplicity. Reject intervening
    // bag aggregates, pagination, updates, and unsafe expressions.
    if (!allowRecursive || optional || nodePresence || allowStoredValues) return false;
    bool after = false, foundConsumer = false;
    for (uint32_t i = 0; i < wholeQuery->getNumQueryParts(); ++i) {
      const auto* current = wholeQuery->getQueryPart(i);
      if (current == &part) after = true;
      if (!after) continue;
      if (current != &part) checkedParts.push_back(current);
      if (setConsumer(*current)) { foundConsumer = true; break; }
      if (!current->hasProjectionBody() || current->hasUpdatingClause()) return false;
      const auto* projection = current->getProjectionBody();
      if (!projection->getAggregateExpressions().empty() ||
          projection->hasSkipOrLimit() || projection->hasOrderByExpressions()) return false;
    }
    if (!foundConsumer) return false;
  }
  std::unordered_set<std::string> retained, removed, boundBefore;
  const std::vector<std::string> keys = nodePresence
      ? std::vector<std::string>{info.getTableUniqName()}
      : std::vector<std::string>{info.getSrcNodeUniqueName(), info.getDstNodeUniqueName()};
  for (const auto& name : keys) {
    const auto source = matchedIndex.nodeUniqNameToPos.find(name);
    if (source == matchedIndex.nodeUniqNameToPos.end()) return false;
    const auto pos = matchedIndex.nodesInfo[source->second].matchedIdx;
    if (pos >= queryIR.nodesInfo.size()) return false;
    retained.insert(queryIR.nodesInfo[pos].uniqName);
  }
  for (const auto& node : matchedIndex.nodesInfo) {
    if (node.matchedIdx >= queryIR.nodesInfo.size()) return false;
    const auto& name = queryIR.nodesInfo[node.matchedIdx].uniqName;
    if (!retained.contains(name)) removed.insert(name);
  }
  for (const auto& rel : matchedIndex.relsInfo) {
    if ((!allowRecursive && rel.relType != QueryRelType::NON_RECURSIVE) ||
        rel.matchedIdx >= queryIR.relsInfo.size()) return false;
    removed.insert(queryIR.relsInfo[rel.matchedIdx].uniqName);
  }
  bool foundPart = false;
  for (uint32_t i = 0; i < wholeQuery->getNumQueryParts(); ++i) {
    const auto* earlier = wholeQuery->getQueryPart(i);
    if (earlier == &part) { foundPart = true; break; }
    if (!earlier->hasProjectionBody()) continue;
    for (const auto& expression : earlier->getProjectionBody()->getProjectionExpressions()) {
      // An input graph identity already constrains this MATCH even when it is
      // absent from this part's outputs. A pair index cannot forget that key.
      for (const auto& name : collectDependentVarNames(expression)) {
        if (removed.contains(name)) return false;
        boundBefore.insert(name);
      }
      boundBefore.insert(expression->getUniqueName());
      if (removed.contains(expression->getUniqueName())) return false;
    }
  }
  if (!foundPart) return false;
  if (optional) {
    // Replace only a complete endpoint set inside this same OPTIONAL clause.
    // One anchor is an input and the counted endpoint is newly introduced;
    // keeping the remaining clause preserves both its matches and its single
    // null-extended row when no endpoint satisfies the remaining pattern.
    if (allowStoredValues || !hasEndpointSetContract(info) || aggregates.empty() ||
        retained.size() != 2) return false;
    bool foundMatch = false;
    for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
      const auto* earlier = part.getReadingClause(i);
      if (earlier == &match) { foundMatch = true; break; }
      if (earlier->getClauseType() != ClauseType::MATCH) return false;
      const auto* graphs = earlier->constCast<BoundMatchClause>().getQueryGraphCollection();
      for (const auto& node : graphs->getQueryNodes())
        boundBefore.insert(node->getUniqueName());
      for (const auto& rel : graphs->getQueryRels())
        boundBefore.insert(rel->getUniqueName());
    }
    if (!foundMatch) return false;
    std::string fresh;
    for (const auto& key : retained) {
      if (boundBefore.contains(key)) continue;
      if (!fresh.empty()) return false;
      fresh = key;
    }
    if (fresh.empty()) return false;
    for (const auto& aggregate : aggregates) {
      const auto& child = aggregate->constCast<AggregateFunctionExpression>().getChild(0);
      if (child->expressionType != ExpressionType::PATTERN ||
          child->dataType.getLogicalTypeID() != LogicalTypeID::NODE ||
          child->getUniqueName() != fresh) return false;
    }
  }

  std::function<bool(const std::shared_ptr<Expression>&, bool)> safeExpression =
      [&](const auto& expression, bool inMatchedPredicate) {
    if (!expression) return true;
    switch (expression->expressionType) {
    case ExpressionType::PROPERTY:
      return !removed.contains(
          expression->template constCast<PropertyExpression>().getVariableName());
    case ExpressionType::PATTERN:
    case ExpressionType::VARIABLE:
      return !removed.contains(expression->getUniqueName());
    case ExpressionType::LITERAL:
    case ExpressionType::PARAMETER:
      return true;
    case ExpressionType::AGGREGATE_FUNCTION:
      if (!countDistinct(*expression)) return false;
      break;
    case ExpressionType::FUNCTION: {
      static const std::set<std::string> deterministic = {
          "+", "-", "*", "/", "%", "LABEL", "STRUCT_EXTRACT", "TIMESTAMP",
          "CAST_TO_INT64", "CAST_TO_DOUBLE", "CAST_TO_STRING", "CAST_TO_DATE",
          "CAST_TO_TIMESTAMP"};
      if (!deterministic.contains(expression->template constCast<ScalarFunctionExpression>()
                                      .getFunction().name)) return false;
      break;
    }
    case ExpressionType::SUBQUERY:
      try {
        if (const auto exists = extractFillExistsPredicate(*expression, queryIR)) {
          if (exists->srcNodePos < queryIR.nodesInfo.size() &&
              exists->dstNodePos < queryIR.nodesInfo.size() &&
              retained.contains(queryIR.nodesInfo[exists->srcNodePos].uniqName) &&
              retained.contains(queryIR.nodesInfo[exists->dstNodePos].uniqName))
            return true;
        }
      } catch (const std::exception&) {}
      // DISTINCT removes duplicate witnesses, not correlations. An endpoint
      // outside the materialized keys may remain bound by an untouched edge
      // in this same mandatory MATCH. Reuse the exact UID/type/scope proof;
      // do not turn those residual bindings into materialized retained keys
      // or apply it to predicates belonging to another clause/projection.
      return inMatchedPredicate && provesResidualMatchExistsInputsSurvive(
          *expression, info, matchedIndex, queryIR, match,
          provedSingleStageEndpointSetSource);
    case ExpressionType::OR:
    case ExpressionType::XOR:
    case ExpressionType::AND:
    case ExpressionType::NOT:
    case ExpressionType::EQUALS:
    case ExpressionType::NOT_EQUALS:
    case ExpressionType::GREATER_THAN:
    case ExpressionType::GREATER_THAN_EQUALS:
    case ExpressionType::LESS_THAN:
    case ExpressionType::LESS_THAN_EQUALS:
    case ExpressionType::IS_NULL:
    case ExpressionType::IS_NOT_NULL:
    case ExpressionType::CASE_ELSE:
      break;
    default:
      return false;
    }
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
      if (!safeExpression(child, inMatchedPredicate)) return false;
    return true;
  };
  for (const auto* checkedPart : checkedParts) {
    for (uint32_t i = 0; i < checkedPart->getNumReadingClause(); ++i) {
      const auto* clause = checkedPart->getReadingClause(i);
      if (clause->getClauseType() != ClauseType::MATCH) return false;
      const auto& other = clause->constCast<BoundMatchClause>();
      if (nodePresence && (other.getMatchClauseType() != MatchClauseType::MATCH || other.hasHint()))
        return false;
      if (&other != &match) {
        for (const auto& node : other.getQueryGraphCollection()->getQueryNodes())
          if (removed.contains(node->getUniqueName())) return false;
        for (const auto& rel : other.getQueryGraphCollection()->getQueryRels())
          if (removed.contains(rel->getUniqueName())) return false;
      }
      for (const auto& predicate : other.getConjunctivePredicates()) {
        if (&other == &match && predicateCoveredByFill(
                *predicate, queryIR, matchedIndex, info.getPredicateTemplates())) continue;
        if (!safeExpression(predicate, &other == &match)) return false;
      }
      for (const auto& rel : other.getQueryGraphCollection()->getQueryRels()) {
        if (!rel->isRecursive()) continue;
        const auto* recursive = rel->getRecursiveInfo();
        if (!safeExpression(recursive->nodePredicate, false) ||
            !safeExpression(recursive->relPredicate, false)) return false;
      }
    }
    if (!safeExpression(checkedPart->getProjectionBodyPredicate(), false)) return false;
    const auto* checkedBody = checkedPart->getProjectionBody();
    for (const auto& expressions : {checkedBody->getProjectionExpressions(),
                                    checkedBody->getGroupByExpressions(),
                                    checkedBody->getOrderByExpressions(), checkedBody->getAggregateExpressions()})
      for (const auto& expression : expressions)
        if (!safeExpression(expression, false)) return false;
  }
  return true;
}

// A complete DISTINCT edge count for one endpoint pair is constant within a
// query group that retains both identities. MAX reads that value once even
// when upstream paths duplicate the pair. The OPTIONAL null row contributes
// zero. No union across different materialization keys is permitted here.
static bool provesCompleteOptionalPairCount(
    const catalog::FillIndexAuxInfo& info, const PatternIR& matchedIndex,
    const PatternIR& queryIR, const BoundMatchClause& match,
    const NormalizedQueryPart& part, main::ClientContext* context,
    const NormalizedSingleQuery* wholeQuery) {
  if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
      !part.hasProjectionBody() ||
      !hasOrderedDerivedRelEndpoints(info, context) ||
      !info.getPredicateTemplates().empty() || !info.getExistsPredicates().empty() ||
      matchedIndex.nodesInfo.size() != 2 || matchedIndex.relsInfo.size() != 1 ||
      queryIR.nodesInfo.size() != 2 || queryIR.relsInfo.size() != 1 ||
      matchedIndex.relsInfo[0].relType != QueryRelType::NON_RECURSIVE ||
      matchedIndex.relsInfo[0].edgeType != queryIR.relsInfo[0].edgeType) return false;
  const auto src = matchedIndex.nodeUniqNameToPos.find(info.getSrcNodeUniqueName());
  const auto dst = matchedIndex.nodeUniqNameToPos.find(info.getDstNodeUniqueName());
  if (src == matchedIndex.nodeUniqNameToPos.end() || dst == matchedIndex.nodeUniqNameToPos.end()) return false;
  const auto querySrc = matchedIndex.nodesInfo[src->second].matchedIdx;
  const auto queryDst = matchedIndex.nodesInfo[dst->second].matchedIdx;
  if (querySrc >= queryIR.nodesInfo.size() || queryDst >= queryIR.nodesInfo.size()) return false;
  // The counted edge disappears. A different clause must not consume its
  // identity or attributes after this replacement.
  const auto& countedEdge = queryIR.relsInfo[0].uniqName;
  for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
    const auto* clause = part.getReadingClause(i);
    if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) continue;
    const auto& other = clause->constCast<BoundMatchClause>();
    if (&other == &match) continue;
    if (collectDependentVarNames(other.getPredicate()).contains(countedEdge)) return false;
    const auto* collection = other.getQueryGraphCollection();
    for (uint32_t j = 0; j < collection->getNumQueryGraphs(); ++j) {
      if (collection->getQueryGraph(j)->containsQueryRel(countedEdge)) return false;
    }
  }
  const std::set<std::string> keys{queryIR.nodesInfo[querySrc].uniqName,
                                   queryIR.nodesInfo[queryDst].uniqName};
  // Reusing a node with an earlier property map can repeat that condition on
  // this OPTIONAL MATCH. A deterministic condition on the retained endpoint
  // keys accepts either every edge in a pair or none, so the complete count
  // remains valid. Keep the predicate at this boundary for null extension.
  // Edge predicates, subqueries and arbitrary functions can select individual
  // source rows and must not consume a precomputed complete count.
  std::function<bool(const std::shared_ptr<Expression>&)> pairPredicate =
      [&](const auto& expression) {
    if (expression == nullptr) return true;
    switch (expression->expressionType) {
    case ExpressionType::LITERAL:
    case ExpressionType::PARAMETER:
      return true;
    case ExpressionType::PROPERTY:
      return keys.contains(expression->template constCast<PropertyExpression>()
                               .getVariableName());
    case ExpressionType::PATTERN:
      return expression->getDataType().getLogicalTypeID() == LogicalTypeID::NODE &&
          keys.contains(expression->getUniqueName());
    default:
      if (!ExpressionTypeUtil::isBoolean(expression->expressionType) &&
          !ExpressionTypeUtil::isComparison(expression->expressionType) &&
          !ExpressionTypeUtil::isNullOperator(expression->expressionType)) return false;
      for (const auto& child : expression->getChildren())
        if (!pairPredicate(child)) return false;
      return true;
    }
  };
  if (!pairPredicate(match.getPredicate())) return false;
  std::set<std::string> groups;
  const auto* body = part.getProjectionBody();
  for (const auto& group : body->getGroupByExpressions()) {
    if (group->expressionType == ExpressionType::PATTERN &&
        group->getDataType().getLogicalTypeID() == LogicalTypeID::NODE &&
        keys.contains(group->getUniqueName())) {
      groups.insert(group->getUniqueName());
    } else if (group->expressionType == ExpressionType::PROPERTY) {
      const auto& property = group->constCast<PropertyExpression>();
      if (property.isSingleLabel() && property.isPrimaryKey() &&
          keys.contains(property.getVariableName()))
        groups.insert(property.getVariableName());
    }
  }
  if (groups != keys) return false;
  auto covered = carriedProjectionInputs(part, wholeQuery);
  for (const auto& aggregate : body->getAggregateExpressions()) covered.insert(aggregate.get());
  if (!completeKeyGroupInputsAreClosed(info, matchedIndex, queryIR, match, part, wholeQuery,
                                      nullptr, nullptr, &covered))
    return false;
  const auto aggregates = body->getAggregateExpressions();
  if (aggregates.empty()) return false;
  return std::all_of(aggregates.begin(), aggregates.end(), [&](const auto& expression) {
    if (expression->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
    const auto& aggregate = expression->template constCast<AggregateFunctionExpression>();
    return aggregate.isDistinct() && aggregate.getFunction().name == "COUNT" &&
        aggregate.getNumChildren() == 1 &&
        aggregate.getChild(0)->getUniqueName() == queryIR.relsInfo[0].uniqName;
  });
}

// A derived pair FILL can also materialize a two-hop middle-node DISTINCT
// count. When the OPTIONAL clause is the complete source, both of its
// endpoints are pinned by primary-key equalities to runtime constants, and
// the only aggregate counts the middle node, every group row of that pair
// reads the same stored value. MAX then cannot multiply it, and the
// null-extended row contributes zero for COUNT.
static bool provesCompleteOptionalPairNodeCount(
    const catalog::FillIndexAuxInfo& info, const PatternIR& matchedIndex,
    const PatternIR& queryIR, const BoundMatchClause& match,
    const NormalizedQueryPart& part, main::ClientContext* context,
    const NormalizedSingleQuery* wholeQuery) {
  if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
      match.hasHint() || !part.hasProjectionBody() ||
      part.hasUpdatingClause() || info.usesWorkloadCompatibility() ||
      !hasOrderedDerivedRelEndpoints(info, context) ||
      matchedIndex.nodesInfo.size() != 3 ||
      matchedIndex.relsInfo.size() != 2 ||
      queryIR.nodesInfo.size() != 3 || queryIR.relsInfo.size() != 2) {
    return false;
  }
  const auto* body = part.getProjectionBody();
  const auto aggregates = body->getAggregateExpressions();
  if (body->getGroupByExpressions().empty() || aggregates.size() != 1) {
    return false;
  }
  const auto aggregateExpr = aggregates[0];
  if (aggregateExpr == nullptr ||
      aggregateExpr->expressionType != ExpressionType::AGGREGATE_FUNCTION) {
    return false;
  }
  const auto& aggregate =
      aggregateExpr->constCast<AggregateFunctionExpression>();
  if (aggregate.getFunction().name != "COUNT" || !aggregate.isDistinct() ||
      aggregate.getNumChildren() != 1) {
    return false;
  }
  const auto& counted = aggregate.getChild(0);
  if (counted == nullptr || counted->expressionType != ExpressionType::PATTERN ||
      counted->getDataType().getLogicalTypeID() != LogicalTypeID::NODE) {
    return false;
  }
  const auto src = matchedIndex.nodeUniqNameToPos.find(info.getSrcNodeUniqueName());
  const auto dst = matchedIndex.nodeUniqNameToPos.find(info.getDstNodeUniqueName());
  const auto mid = queryIR.nodeUniqNameToPos.find(counted->getUniqueName());
  if (src == matchedIndex.nodeUniqNameToPos.end() ||
      dst == matchedIndex.nodeUniqNameToPos.end() ||
      mid == queryIR.nodeUniqNameToPos.end() || src->second == dst->second) {
    return false;
  }
  const auto querySrc = matchedIndex.nodesInfo[src->second].matchedIdx;
  const auto queryDst = matchedIndex.nodesInfo[dst->second].matchedIdx;
  const auto matchedMid = queryIR.nodesInfo[mid->second].matchedIdx;
  if (querySrc >= queryIR.nodesInfo.size() ||
      queryDst >= queryIR.nodesInfo.size() || querySrc == queryDst ||
      matchedMid == UINT64_MAX || matchedMid >= matchedIndex.nodesInfo.size() ||
      matchedMid == src->second || matchedMid == dst->second) {
    return false;
  }
  // The complete source must be a src-middle-dst path. A partially matched
  // or differently shaped source cannot describe the counted middle set.
  std::unordered_set<uint64_t> nodePositions, relPositions;
  for (const auto& node : matchedIndex.nodesInfo) {
    if (node.matchedIdx >= queryIR.nodesInfo.size() ||
        !nodePositions.insert(node.matchedIdx).second) return false;
  }
  for (const auto& rel : matchedIndex.relsInfo) {
    if (rel.matchedIdx >= queryIR.relsInfo.size() ||
        rel.relType != QueryRelType::NON_RECURSIVE ||
        rel.edgeType != queryIR.relsInfo[rel.matchedIdx].edgeType ||
        !relPositions.insert(rel.matchedIdx).second) return false;
    const bool fromMid = rel.srcNodeIdx == matchedMid;
    const bool toMid = rel.dstNodeIdx == matchedMid;
    if (fromMid == toMid) return false;
    const auto other = fromMid ? rel.dstNodeIdx : rel.srcNodeIdx;
    if (other != src->second && other != dst->second) return false;
  }
  if (nodePositions.size() != queryIR.nodesInfo.size() ||
      relPositions.size() != queryIR.relsInfo.size()) {
    return false;
  }
  // The replaced OPTIONAL suffix must be final in its reading part. A later
  // clause could keep consuming the removed middle identity.
  bool foundMatch = false;
  for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
    const auto* clause = part.getReadingClause(i);
    if (clause == &match) {
      foundMatch = i + 1 == part.getNumReadingClause();
      break;
    }
    if (clause->getClauseType() != ClauseType::MATCH) return false;
  }
  if (!foundMatch) {
    return false;
  }
  // The middle node and both source edges disappear with the substitution.
  // Nothing outside the proved aggregate may keep reading their identities.
  auto covered = carriedProjectionInputs(part, wholeQuery);
  for (const auto& aggregate : aggregates) covered.insert(aggregate.get());
  if (!completeKeyGroupInputsAreClosed(info, matchedIndex, queryIR, match, part,
                                      wholeQuery, nullptr, nullptr, &covered)) {
    return false;
  }
  // Primary-key equality to a runtime constant casts the endpoint to at most
  // one node, so the stored pair key is fixed for every group row.
  const auto* collection = match.getQueryGraphCollection();
  if (collection == nullptr || collection->getNumQueryGraphs() != 1) {
    return false;
  }
  const auto* graph = collection->getQueryGraph(0);
  const auto pkBound = [&](uint64_t queryPos) {
    const auto& unique = queryIR.nodesInfo[queryPos].uniqName;
    const auto node = graph->containsQueryNode(unique)
        ? graph->getQueryNode(unique) : nullptr;
    if (node == nullptr || node->getNumEntries() != 1) return false;
    for (const auto& predicate : match.getConjunctivePredicates()) {
      if (predicate->expressionType != ExpressionType::EQUALS ||
          predicate->getNumChildren() != 2) continue;
      for (idx_t side = 0; side < 2; ++side) {
        const auto& key = predicate->getChild(side);
        const auto& value = predicate->getChild(1 - side);
        if (key->expressionType != ExpressionType::PROPERTY ||
            (value->expressionType != ExpressionType::PARAMETER &&
             value->expressionType != ExpressionType::LITERAL)) continue;
        const auto& property = key->constCast<PropertyExpression>();
        if (property.getVariableName() == unique && property.isPrimaryKey()) {
          return true;
        }
      }
    }
    return false;
  };
  return pkBound(querySrc) && pkBound(queryDst);
}

static std::unordered_set<std::string> collectEndpointNodeNames(
    const QueryGraph& graph, const catalog::FillIndexAuxInfo& indexInfo) {
  std::unordered_set<std::string> endpointNames;
  for (auto& node : graph.getQueryNodes()) {
    if (nodeHasTableID(node, indexInfo.getSrcTableId()) ||
        nodeHasTableID(node, indexInfo.getDstTableId())) {
      endpointNames.insert(node->getUniqueName());
    }
  }
  return endpointNames;
}

static bool queryPartHasDirectedRelAnchor(
    NormalizedQueryPart& queryPart, BoundMatchClause& matchClause,
    const catalog::FillIndexAuxInfo& indexInfo, const RelLabelMap& relLabels) {
  auto* currentGraph =
      matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
  if (currentGraph == nullptr) {
    return false;
  }
  auto endpointNames = collectEndpointNodeNames(*currentGraph, indexInfo);
  if (endpointNames.size() < 2) {
    return false;
  }

  for (uint32_t i = 0; i < queryPart.getNumReadingClause(); ++i) {
    auto* clause = queryPart.getReadingClause(i);
    if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
      continue;
    }
    auto& anchorMatch = clause->cast<BoundMatchClause>();
    if (anchorMatch.getMatchClauseType() != MatchClauseType::MATCH) {
      continue;
    }
    auto* collection = anchorMatch.getQueryGraphCollection();
    for (uint32_t graphIdx = 0; graphIdx < collection->getNumQueryGraphs();
         ++graphIdx) {
      auto* graph = collection->getQueryGraph(graphIdx);
      if (graph == nullptr) {
        continue;
      }
      for (auto& rel : graph->getQueryRels()) {
        if (rel == nullptr || rel->getSingleEntry() == nullptr ||
            rel->getDirectionType() != RelDirectionType::SINGLE ||
            tableLabel(rel->getSingleEntry(), relLabels) !=
                indexInfo.getTableName()) {
          continue;
        }
        if (endpointNames.contains(rel->getSrcNode()->getUniqueName()) &&
            endpointNames.contains(rel->getDstNode()->getUniqueName())) {
          return true;
        }
      }
    }
  }
  return false;
}

static bool indexHasDirectionAwareSiblingColumns(
    main::ClientContext* clientContext,
    const catalog::FillIndexAuxInfo& indexInfo) {
  if (clientContext == nullptr) {
    return false;
  }
  auto* tableEntry = catalog::resolveFillTargetTable(indexInfo, *clientContext);
  if (tableEntry == nullptr) {
    return false;
  }
  for (auto& property : tableEntry->getProperties()) {
    if (directionAwareCounterpartColumns(*tableEntry, property.getName())
            .has_value()) {
      return true;
    }
  }
  const auto counterpartName = [](const std::string& propertyName)
      -> std::optional<std::string> {
    constexpr std::string_view fwdSuffix{"_fwd"};
    constexpr std::string_view revSuffix{"_rev"};
    if (endsWith(propertyName, std::string(fwdSuffix))) {
      return propertyName.substr(0, propertyName.size() - fwdSuffix.size()) +
             std::string(revSuffix);
    }
    if (endsWith(propertyName, std::string(revSuffix))) {
      return propertyName.substr(0, propertyName.size() - revSuffix.size()) +
             std::string(fwdSuffix);
    }
    return std::nullopt;
  };
  for (const auto& targetColumn : indexInfo.getTargetColumns()) {
    const auto counterpart = counterpartName(targetColumn);
    if (!counterpart.has_value()) {
      continue;
    }
    for (auto* rawEntry : clientContext->getCatalog()->getExtendedIndexEntries(
             clientContext->getTransaction())) {
      if (rawEntry == nullptr) {
        continue;
      }
      const auto& sibling = rawEntry->getAuxInfoUnsafe()
                                .cast<catalog::FillIndexAuxInfo>();
      if (sibling.getFillType() != catalog::FillEntryType::REL ||
          sibling.getTableName() != indexInfo.getTableName()) {
        continue;
      }
      if (std::find(sibling.getTargetColumns().begin(),
                    sibling.getTargetColumns().end(), *counterpart) !=
          sibling.getTargetColumns().end()) {
        return true;
      }
    }
  }
  return false;
}

static std::optional<size_t> findLocalAnchorNodePos(
    const PatternIR& nodesIR, const catalog::FillIndexAuxInfo& indexInfo) {
  const auto anchorIndexPos = findAnchorInIndexIR(indexInfo);
  for (size_t nodePos = 0; nodePos < nodesIR.nodesInfo.size(); ++nodePos) {
    if (nodesIR.nodesInfo[nodePos].matchedIdx == anchorIndexPos) {
      return nodePos;
    }
  }
  return std::nullopt;
}

}  // namespace

bool RewriterV4::provesNodePresenceSetSourceCached(const catalog::FillIndexAuxInfo& info) {
  auto [cached, inserted] = nodePresenceSetSourceProofs.try_emplace(&info, false);
  if (inserted) cached->second = provesNodePresenceSetSource(info, *clientContext);
  return cached->second;
}

bool RewriterV4::provesSingleStageEndpointSetSourceCached(const catalog::FillIndexAuxInfo& info) {
  auto [cached, inserted] = endpointSetSourceProofs.try_emplace(&info, false);
  if (inserted) cached->second = provesSingleStageEndpointSetSource(info, *clientContext);
  return cached->second;
}

bool RewriterV4::provesAggregateEndpointSetSourceCached(const catalog::FillIndexAuxInfo& info) {
  auto [cached, inserted] = aggregateEndpointSetSourceProofs.try_emplace(&info, false);
  if (inserted) cached->second = provesAggregateEndpointSetSource(info, *clientContext);
  return cached->second;
}

bool RewriterV4::provesProjectionRowSourceCached(const catalog::FillIndexAuxInfo& info) {
  auto [cached, inserted] = projectionRowSourceProofs.try_emplace(&info, false);
  if (inserted) cached->second = provesProjectionRowSource(info, *clientContext);
  return cached->second;
}

std::optional<RewriterV4::FillTableContext> RewriterV4::getFillTableContext(
    const catalog::FillIndexAuxInfo& indexInfo) const {
  auto* catalog = clientContext->getCatalog();
  auto* transaction = clientContext->getTransaction();
  auto* fillTableEntry = catalog::resolveFillTargetTable(indexInfo, *clientContext);
  if (fillTableEntry == nullptr) {
    return std::nullopt;
  }
  return FillTableContext{fillTableEntry, fillTableEntry->getTableID()};
}

std::shared_ptr<PropertyExpression> RewriterV4::makeFillPropertyExpression(
    const FillTableContext& fillTable,
    const PropertyRewriteTarget& target) const {
  auto propType =
      fillTable.entry->getProperty(target.newPropertyName).getType().copy();
  common::table_id_map_t<SingleLabelPropertyInfo> infos;
  infos.insert({fillTable.tableID,
                SingleLabelPropertyInfo(true /* exists */,
                                        false /* isPrimaryKey */)});
  for (const auto& additional : additionalFillTables) {
    if (additional.tableID == fillTable.tableID ||
        !additional.entry->containsProperty(target.newPropertyName) ||
        additional.entry->getProperty(target.newPropertyName).getType() !=
            propType) {
      continue;
    }
    infos.insert({additional.tableID,
                  SingleLabelPropertyInfo(true /* exists */,
                                          false /* isPrimaryKey */)});
  }
  return std::make_shared<PropertyExpression>(
      std::move(propType), target.newPropertyName, target.newVarUniqueName,
      target.newVarRawName, std::move(infos));
}

PatternIR RewriterV4::buildMergedQueryIR(
    const NormalizedSingleQuery& query) const {
  std::vector<PatternIR> patterns;
  for (uint32_t i = 0; i < query.getNumQueryParts(); ++i) {
    auto* queryPart = query.getQueryPart(i);
    if (queryPart == nullptr || queryPart->getNumReadingClause() == 0) {
      continue;
    }
    for (uint32_t j = 0; j < queryPart->getNumReadingClause(); ++j) {
      auto* clause = queryPart->getReadingClause(j);
      if (clause == nullptr ||
          clause->getClauseType() != ClauseType::MATCH) {
        continue;
      }
      auto& matchClause = clause->cast<BoundMatchClause>();
      auto* graphCollection = matchClause.getQueryGraphCollectionUnsafe();
      if (graphCollection == nullptr) {
        continue;
      }
      for (uint32_t g = 0; g < graphCollection->getNumQueryGraphs(); ++g) {
        auto* graph = graphCollection->getQueryGraph(g);
        if (graph == nullptr) {
          continue;
        }
        patterns.emplace_back(convertGraphPatternToIR(*graph));
      }
    }
  }
  if (patterns.empty()) {
    return PatternIR{};
  }
  if (patterns.size() == 1) {
    return patterns[0];
  }
  // These graphs belong to one already bound query. A WITH alias carries its
  // unique identity, whereas a reused spelling after a scope boundary may
  // denote a different node (and even a different table). The generic IR
  // merger also serves separately bound sources and permits a raw-name
  // fallback; disable that fallback only for this bound-query merge.
  std::unordered_map<std::string, std::string> originalNames;
  for (auto& pattern : patterns) {
    for (auto& node : pattern.nodesInfo) {
      originalNames.try_emplace(node.uniqName, node.varName);
      node.varName.clear();
    }
  }
  std::vector<std::vector<uint32_t>> nodeRemaps;
  auto merged = PatternIR::merge(patterns, nodeRemaps);
  for (auto& node : merged.nodesInfo) {
    node.varName = originalNames.at(node.uniqName);
  }
  return merged;
}

void RewriterV4::propagateMatchedIndices(const PatternIR& mergedQueryIR,
                                          PatternIR& localIR) const {
  // Propagate node matchedIdx from merged to local using uniqName.
  for (size_t i = 0; i < localIR.nodesInfo.size(); ++i) {
    const auto& uniq = localIR.nodesInfo[i].uniqName;
    auto it = mergedQueryIR.nodeUniqNameToPos.find(uniq);
    if (it != mergedQueryIR.nodeUniqNameToPos.end()) {
      localIR.nodesInfo[i].matchedIdx =
          mergedQueryIR.nodesInfo[it->second].matchedIdx;
    }
  }
  // Propagate rel matchedIdx.
  for (size_t i = 0; i < localIR.relsInfo.size(); ++i) {
    const auto& uniq = localIR.relsInfo[i].uniqName;
    auto it = mergedQueryIR.relUniqueNameToPos.find(uniq);
    if (it != mergedQueryIR.relUniqueNameToPos.end()) {
      localIR.relsInfo[i].matchedIdx =
          mergedQueryIR.relsInfo[it->second].matchedIdx;
    }
  }
}

std::optional<RewriterV4::IndexRewriteCandidate>
RewriterV4::makeRewriteCandidate(BoundMatchClause& matchClause,
                                  PatternIR& nodesIR,
                                  catalog::IndexCatalogEntry* entry,
                                  const PatternIR& preMatchedIndexIR) {
  auto* queryGraph =
      matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
  if (queryGraph == nullptr || entry == nullptr) {
    return std::nullopt;
  }
  auto& indexInfo = entry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  (void)preMatchedIndexIR;

  auto localIndexIR = indexInfo.getPatternIR();
  std::optional<SplitRelPattern> split;
  if (indexInfo.getFillType() == FillEntryType::REL &&
      localIndexIR.relsInfo.size() == localIndexIR.nodesInfo.size()) {
    split = splitFillAnchorRelationship(
        indexInfo.getPatternIR(), indexInfo, clientContext->getCatalog(),
        clientContext->getTransaction(), relLabels);
  }
  // For an existing relationship host, K closes the interaction path P.
  // The catalog identifies K; the path walk fixes the other edge images
  // before K is matched between its endpoint images. Other shapes retain
  // the complete graph matcher.
  const auto hostRelPos = split.has_value()
      ? std::optional<size_t>{split->anchorRelPos} : std::nullopt;
  auto [matchedLocally, _] = PatternIR::findMatch(
      nodesIR, localIndexIR, entry->getName(), [] { return true; }, false,
      hostRelPos);
  if (!matchedLocally && !split && indexInfo.getFillType() == FillEntryType::REL &&
      localIndexIR.relsInfo.size() == 1 && localIndexIR.nodesInfo.size() == 2 &&
      localIndexIR.nodesInfo[0].nodeLabels != localIndexIR.nodesInfo[1].nodeLabels) {
    // The two written directions can denote the same rows when the physical
    // table cannot connect these bound endpoint labels in reverse.
    matchedLocally = PatternIR::findMatch(nodesIR, localIndexIR, entry->getName(),
        [&] { return sourceDirectionsCoverMatchedRows(localIndexIR, nodesIR, clientContext); },
        true).first;
  }
  IndexRewriteCandidate candidate{entry, &indexInfo, std::move(localIndexIR),
                                  queryGraph};
  if (!matchedLocally) {
    // The EXISTS proof uses a complete local endpoint mapping. Partial REL
    // anchors and recursive weight coverage do not establish that proof.
    if (!indexInfo.getExistsPredicates().empty()) return std::nullopt;
    if (!split) {
      split = splitFillAnchorRelationship(
          indexInfo.getPatternIR(), indexInfo, clientContext->getCatalog(),
          clientContext->getTransaction(), relLabels);
    }
    if (split.has_value()) {
      auto [matchedInteraction, splitStart] = PatternIR::findMatch(
          nodesIR, split->interactionPattern, entry->getName());
      (void)splitStart;
      if (matchedInteraction) {
        auto splitCandidateIR = indexInfo.getPatternIR();
        for (size_t nodePos = 0;
             nodePos < splitCandidateIR.nodesInfo.size(); ++nodePos) {
          splitCandidateIR.nodesInfo[nodePos].matchedIdx =
              split->interactionPattern.nodesInfo[nodePos].matchedIdx;
        }
        for (auto& rel : splitCandidateIR.relsInfo) {
          rel.matchedIdx = UINT64_MAX;
          auto matchedRel = split->interactionPattern.relUniqueNameToPos.find(
              rel.uniqName);
          if (matchedRel !=
              split->interactionPattern.relUniqueNameToPos.end()) {
            rel.matchedIdx = split->interactionPattern
                                 .relsInfo[matchedRel->second]
                                 .matchedIdx;
          }
        }
        candidate.indexIR = std::move(splitCandidateIR);
        candidate.splitRelAnchor = true;
        return candidate;
      }
    }
    // A recursive relationship can consume a filled weight property without
    // deleting the pattern. All structural rewrites require a complete local
    // match so merged graph offsets can never leak into a QueryGraph.
    candidate.indexIR = preMatchedIndexIR;
    if (matchesWeightedRecursiveRelPropertyIndex(candidate)) {
      candidate.weightedRecursiveRelCoverageOnly = true;
      return candidate;
    }
    return std::nullopt;
  }

  if (indexInfo.fillType == FillEntryType::VARIADIC_REL) {
    if (!matchesVariadicRelationshipIndex(candidate, nodesIR)) {
      return std::nullopt;
    }
  }
  return candidate;
}

bool RewriterV4::matchesWeightedRecursiveRelPropertyIndex(
    const IndexRewriteCandidate& candidate) const {
  auto& indexInfo = *candidate.info;
  if (!indexInfo.isRewriteReady()) return false;
  auto* queryGraph = candidate.queryGraph;
  if (indexInfo.fillType != FillEntryType::REL || queryGraph == nullptr ||
      indexInfo.targetColumns.empty()) {
    return false;
  }
  auto* catalog = clientContext->getCatalog();
  auto* transaction = clientContext->getTransaction();
  for (auto& rel : queryGraph->getQueryRels()) {
    if (rel == nullptr || rel->getRecursiveInfo() == nullptr ||
        rel->getSingleEntry() == nullptr ||
        tableLabel(rel->getSingleEntry(), relLabels) !=
            indexInfo.getTableName()) {
      continue;
    }
    auto& bindData = rel->getRecursiveInfo()->bindData;
    if (bindData == nullptr || bindData->weightPropertyExpr == nullptr ||
        bindData->weightPropertyExpr->expressionType !=
            ExpressionType::PROPERTY) {
      continue;
    }
    const auto weightPropName =
        bindData->weightPropertyExpr->constPtrCast<PropertyExpression>()
            ->getPropertyName();
    if (std::find(indexInfo.targetColumns.begin(), indexInfo.targetColumns.end(),
                  weightPropName) == indexInfo.targetColumns.end()) {
      continue;
    }
    const auto srcTableIDs = rel->getSrcNode()->getTableIDs();
    const auto dstTableIDs = rel->getDstNode()->getTableIDs();
    const auto srcMatches =
        std::find(srcTableIDs.begin(), srcTableIDs.end(), indexInfo.srcTableId) !=
        srcTableIDs.end();
    const auto dstMatches =
        std::find(dstTableIDs.begin(), dstTableIDs.end(), indexInfo.dstTableId) !=
        dstTableIDs.end();
    const auto reversedMatches =
        rel->getDirectionType() == RelDirectionType::BOTH &&
        std::find(srcTableIDs.begin(), srcTableIDs.end(), indexInfo.dstTableId) !=
            srcTableIDs.end() &&
        std::find(dstTableIDs.begin(), dstTableIDs.end(), indexInfo.srcTableId) !=
            dstTableIDs.end();
    if (srcMatches && dstMatches) {
      return true;
    }
    if (reversedMatches) {
      return true;
    }
  }
  return false;
}

bool RewriterV4::matchesVariadicRelationshipIndex(
    const IndexRewriteCandidate& candidate, PatternIR& nodesIR) const {
  auto& indexInfo = *candidate.info;
  auto& indexIR = candidate.indexIR;

  auto* queryGraph = candidate.queryGraph;
  NEUG_ASSERT(indexIR.nodesInfo.size() == 2 &&
              indexIR.nodesInfo[0].matchedIdx != UINT64_MAX &&
              indexIR.nodesInfo[1].matchedIdx != UINT64_MAX);
  const auto localPos1 = indexIR.nodesInfo[0].matchedIdx;
  const auto localPos2 = indexIR.nodesInfo[1].matchedIdx;
  if (localPos1 >= nodesIR.nodesInfo.size() ||
      localPos2 >= nodesIR.nodesInfo.size()) {
    return false;
  }
  const auto& name1 = nodesIR.nodesInfo[localPos1].uniqName;
  const auto& name2 = nodesIR.nodesInfo[localPos2].uniqName;
  auto qIt1 = queryGraph->queryNodeNameToPosMap.find(name1);
  auto qIt2 = queryGraph->queryNodeNameToPosMap.find(name2);
  if (qIt1 == queryGraph->queryNodeNameToPosMap.end() ||
      qIt2 == queryGraph->queryNodeNameToPosMap.end()) {
    return false;
  }

  auto pos1 = qIt1->second;
  auto pos2 = qIt2->second;
  neug::binder::RelExpression* varLengthExpr = nullptr;
  for (auto& rel : queryGraph->getQueryRels()) {
    if ((rel->getSrcNode() == queryGraph->getQueryNode(pos1) &&
         rel->getDstNode() == queryGraph->getQueryNode(pos2)) ||
        (rel->getSrcNode() == queryGraph->getQueryNode(pos2) &&
         rel->getDstNode() == queryGraph->getQueryNode(pos1))) {
      varLengthExpr = rel.get();
      break;
    }
  }
  // The materialized shortcut edge does not retain path depth. Therefore a
  // query with narrower bounds cannot filter an unbounded shortcut correctly;
  // only identical recursive bounds are safe to rewrite.
  if (varLengthExpr == nullptr ||
      varLengthExpr->getRecursiveInfo() == nullptr ||
      varLengthExpr->getRecursiveInfo()->bindData->lowerBound !=
          indexInfo.getRecursiveRelLowerBound() ||
      varLengthExpr->getRecursiveInfo()->bindData->upperBound !=
          indexInfo.getRecursiveRelUpperBound()) {
    return false;
  }

  if (!indexInfo.getSrcNodeUniqueName().empty() ||
      !indexInfo.getDstNodeUniqueName().empty()) {
    if (indexIR.relsInfo.size() != 1 ||
        indexIR.relsInfo[0].matchedIdx >= nodesIR.relsInfo.size() ||
        nodesIR.relsInfo[indexIR.relsInfo[0].matchedIdx].edgeType != indexIR.relsInfo[0].edgeType ||
        nodesIR.relsInfo[indexIR.relsInfo[0].matchedIdx].uniqName != varLengthExpr->getUniqueName() ||
        !orderedRecursiveCoverage(indexInfo, indexIR, *queryGraph, clientContext)) return false;
  }

  const auto& predicates = indexInfo.getPredicateTemplates();
  if (predicates.empty()) {
    if (varLengthExpr->getRecursiveInfo()->nodePredicate ||
        varLengthExpr->getRecursiveInfo()->relPredicate) return false;
  } else {
    const auto signature = fillRecursiveSignature(*varLengthExpr);
    if (!signature || predicates != std::vector<std::string>{*signature}) return false;
  }
  auto& bindData = varLengthExpr->getRecursiveInfo()->bindData;
  if (bindData->weightPropertyExpr == nullptr) {
    return true;
  }
  // A computed weight is not a materialized column, so no FILL index can
  // supply it and the shortcut edge cannot stand in for the traversal.
  if (bindData->weightPropertyExpr->expressionType != ExpressionType::PROPERTY) {
    return false;
  }
  auto weightPropName =
      bindData->weightPropertyExpr->constPtrCast<PropertyExpression>()
          ->getPropertyName();
  return std::find(indexInfo.targetColumns.begin(), indexInfo.targetColumns.end(),
                   weightPropName) != indexInfo.targetColumns.end();
}

RewriterV4::RetainedPatternVariables
RewriterV4::collectRetainedPatternVariables(
    BoundMatchClause& matchClause,
    const catalog::FillIndexAuxInfo& indexInfo,
    const PatternIR& matchedIndexIR) const {
  RetainedPatternVariables retained;
  if (indexInfo.fillType != FillEntryType::REL) {
    return retained;
  }
  auto* graph =
      matchClause.getQueryGraphCollectionUnsafe()->getQueryGraphUnsafe(0);
  if (graph == nullptr) {
    return retained;
  }
  // Equal labels do not identify retained variables: a source may contain
  // several Compound/Gene nodes while the materialization keeps only two.
  for (const auto& node : collectMatchedFillEndpointNodes(
           *graph, indexInfo, matchedIndexIR.nodesInfo)) {
    retained.nodeUniqueNames.insert(node->getUniqueName());
  }
  for (auto& rel : graph->getQueryRels()) {
    if (rel != nullptr && rel->getSingleEntry() != nullptr &&
        tableLabel(rel->getSingleEntry(), relLabels) ==
            indexInfo.getTableName()) {
      retained.relUniqueNames.insert(rel->getUniqueName());
    }
  }
  return retained;
}

bool RewriterV4::validateRewriteCandidate(
    BoundMatchClause& matchClause, NormalizedQueryPart& queryPart,
    PatternIR& nodesIR, IndexRewriteCandidate& candidate) {
  const auto decline = [&](int line) { VLOG(2) << "FILL coverage declined at " << line << ": " << candidate.entry->getName(); return false; };
  aggregateTemplateDeclines.clear();
  if (!sourceDirectionsCoverMatchedRows(candidate.indexIR, nodesIR,
                                        clientContext)) return decline(__LINE__);
  auto& indexInfo = *candidate.info;
  auto& indexIR = candidate.indexIR;
  // Every persisted predicate must be present in this MATCH before any
  // complete-group source proof can authorize the candidate. The same keys
  // are reused by the detailed predicate checks below. This cheaply rejects
  // another parameter window with the same graph shape (for example BI16 A
  // while matching the B region) before binding its FILL source.
  std::vector<std::string> queryPredicateTemplates;
  if (matchClause.hasPredicate()) {
    for (const auto& predicate : matchClause.getConjunctivePredicates()) {
      queryPredicateTemplates.push_back(
          canonicalizePredicateForMatchedIndex(*predicate, nodesIR, indexIR));
      if (auto signature = fillPredicateSignature(*predicate, nodesIR, true,
              clientContext->getCatalog(), clientContext->getTransaction()))
        queryPredicateTemplates.push_back(*signature);
    }
  }
  // Recursive edges of this MATCH, with their bounds and inline predicates. An
  // index recorded over another recursive signature is not offered.
  for (const auto& rel : matchClause.getQueryGraphCollection()->getQueryRels())
    if (rel->isRecursive())
      if (auto signature = fillRecursiveSignature(*rel))
        queryPredicateTemplates.push_back(*signature);
  // [merge] S3: a missing template may be supplied by a fact proven on an
  // unchanged incoming endpoint (selection f1ca1f4c). Such facts are valid
  // only for a complete pair DISTINCT count; that is checked after the proof.
  bool needsIncomingFacts = false;
  for (const auto& fillPredicate : indexInfo.getPredicateTemplates()) {
    if (fillPredicate.starts_with(DISTINCT_FILL_SHAPE_PREFIX)) continue;
    if (indexInfo.isVariadicRelIndex() && fillPredicate.starts_with(FILL_RECURSIVE_SIGNATURE_PREFIX)) continue;
    if (fillPredicate == ENDPOINT_SET_CONTRACT ||
        fillPredicate == RECURSIVE_ENDPOINT_CONTRACT) continue;
    const auto present = [&] {
      return std::find(queryPredicateTemplates.begin(), queryPredicateTemplates.end(),
                       fillPredicate) != queryPredicateTemplates.end();
    };
    if (present()) continue;
    if (!needsIncomingFacts) {
      needsIncomingFacts = true;
      const auto factRetained =
          collectRetainedPatternVariables(matchClause, indexInfo, indexIR);
      for (const auto& predicate : guaranteedIncomingNodePredicates(
               matchClause, queryPart, currentQuery_, factRetained.nodeUniqueNames))
        queryPredicateTemplates.push_back(
            canonicalizePredicateForMatchedIndex(*predicate, nodesIR, indexIR));
      if (present()) continue;
    }
    return decline(__LINE__);
  }
  aggregateEndpointPresenceOnlyCandidate =
      (provesAggregateEndpointSetSourceCached(*candidate.info) &&
      provesEndpointSetConsumer(*candidate.info, candidate.indexIR, nodesIR,
          matchClause, queryPart, clientContext, true /* allowStoredValues */,
          false /* allowRecursive */, currentQuery_)) ||
      (completeAggregateInputIsClosed && provesNodePresenceSetSourceCached(*candidate.info) &&
       provesEndpointSetConsumer(*candidate.info, candidate.indexIR, nodesIR,
          matchClause, queryPart, clientContext, true /* allowStoredValues */,
          false /* allowRecursive */, currentQuery_, true /* nodePresence */));
  completePairDistinctCountCandidate = provesCompleteOptionalPairCount(
      *candidate.info, candidate.indexIR, nodesIR, matchClause, queryPart,
      clientContext, currentQuery_) ||
      provesCompleteOptionalPairNodeCount(
          *candidate.info, candidate.indexIR, nodesIR, matchClause, queryPart,
          clientContext, currentQuery_) ||
      provesCompleteKeyGroupDistinctCounts(*candidate.info, candidate.indexIR,
          nodesIR, matchClause, queryPart, *clientContext, currentQuery_,
          carriedProjectionInputs(queryPart, currentQuery_)) ||
      provesCompleteNodeAggregateGroup(*candidate.info, candidate.indexIR,
          nodesIR, matchClause, queryPart, *clientContext, currentQuery_);
  // [merge] S3: incoming endpoint facts may only complete the FILL predicate
  // templates of a complete pair DISTINCT count candidate.
  if (needsIncomingFacts && !completePairDistinctCountCandidate)
    return decline(__LINE__);
  // Joined input rows keep the ordinary multiplicity-preserving SUM.
  completeNodeCountRowsCandidate = !completePairDistinctCountCandidate &&
      provesCompleteNodeAggregateGroup(*candidate.info, candidate.indexIR,
          nodesIR, matchClause, queryPart, *clientContext, currentQuery_,
          true /* joinedRows */);
  // The complete-group and endpoint proofs above already authorize a full
  // aggregate substitution. Avoid re-binding the FILL source merely to
  // discover that a fallback restriction is inapplicable.
  // A retained-value AVG can instead use a public COUNT(*) as its weight.
  // Let the later count-backed target and coverage proofs decide this case.
  const auto candidateAggregates = queryPart.hasProjectionBody()
      ? queryPart.getProjectionBody()->getAggregateExpressions() : expression_vector{};
  const bool countBackedAveragePotential =
      (indexInfo.getFillType() == FillEntryType::NODE ||
       (hasOrderedDerivedRelEndpoints(indexInfo, clientContext) &&
        completeAggregateInputIsClosed && currentQuery_ != nullptr &&
        currentQuery_->getNumQueryParts() == 1 &&
        nodesIR.nodesInfo.size() == indexIR.nodesInfo.size() &&
        nodesIR.relsInfo.size() == indexIR.relsInfo.size())) &&
      !indexInfo.usesWorkloadCompatibility() &&
      matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
      std::any_of(candidateAggregates.begin(), candidateAggregates.end(),
                  [](const auto& expression) {
                    if (!expression || expression->expressionType !=
                        ExpressionType::AGGREGATE_FUNCTION) return false;
                    const auto& average = expression->template constCast<AggregateFunctionExpression>();
                    return average.getFunction().name == "AVG" && !average.isDistinct() &&
                        average.getNumChildren() == 1 &&
                        expression->getDataType().getLogicalTypeID() == LogicalTypeID::DOUBLE &&
                        average.getChild(0)->expressionType == ExpressionType::PROPERTY;
                  });
  if (!completePairDistinctCountCandidate && !completeNodeCountRowsCandidate &&
      !aggregateEndpointPresenceOnlyCandidate && !countBackedAveragePotential &&
      requiresCompleteAggregateRead(*candidate.info, clientContext)) {
    VLOG(1) << "FILL declined: complete aggregate proof " << candidate.entry->getName();
    return decline(__LINE__);
  }
  if (candidate.weightedRecursiveRelCoverageOnly) {
    return true;
  }
  const bool endpointSetResidualSource = provesSingleStageEndpointSetSourceCached(indexInfo);
  if (indexInfo.getFillType() == FillEntryType::NODE &&
      !indexInfo.getPresenceColumns().empty()) {
    // A mandatory projection FILL must filter anchors without a source row.
    // Optional projection substitution needs null-extension of every output;
    // this local path cannot prove that contract.
    const auto fillTable = getFillTableContext(indexInfo);
    if (binder == nullptr || !fillTable.has_value() ||
        matchClause.getMatchClauseType() != MatchClauseType::MATCH) return decline(__LINE__);
    for (const auto& name : indexInfo.getPresenceColumns()) {
      if (!fillTable->entry->containsProperty(name) ||
          fillTable->entry->getProperty(name).getType().getLogicalTypeID() !=
              LogicalTypeID::BOOL) return decline(__LINE__);
    }
  }
  // Older version3 catalogs lack the text templates required by this matcher.
  if (indexInfo.getPredicateExpr() != nullptr &&
      indexInfo.getPredicateTemplates().empty()) return decline(__LINE__);
  if (!indexInfo.getExistsPredicates().empty()) {
    // Graph predicate substitution currently proves mandatory fixed-hop
    // scopes. OPTIONAL and compatibility-flattened scopes need separate proofs.
    if (matchClause.getMatchClauseType() != MatchClauseType::MATCH ||
        indexInfo.usesWorkloadCompatibility()) return decline(__LINE__);
    const auto predicates = matchClause.getConjunctivePredicates();
    for (const auto& expected : indexInfo.getExistsPredicates()) {
      const auto key = fillExistsPredicateKey(expected);
      if (std::none_of(predicates.begin(), predicates.end(), [&](const auto& p) {
            return canonicalizePredicateForMatchedIndex(*p, nodesIR, indexIR) == key;
          })) return decline(__LINE__);
    }
  }
  auto retained = collectRetainedPatternVariables(matchClause, indexInfo, indexIR);
  const bool recursiveEndpoint = hasRecursiveEndpointContract(indexInfo);
  if (recursiveEndpoint && !matchesRecursiveEndpointSource(
          indexInfo, indexIR, nodesIR, matchClause, clientContext)) return decline(__LINE__);
  if ((hasEndpointSetContract(indexInfo) || recursiveEndpoint) &&
      !provesEndpointSetConsumer(indexInfo, indexIR, nodesIR, matchClause,
                                 queryPart, clientContext, false, recursiveEndpoint,
                                 currentQuery_, false, endpointSetResidualSource)) return decline(__LINE__);

  if (indexInfo.fillType == FillEntryType::REL) {
    // Every source variable incident to a surviving edge must remain one of
    // the materialized keys. A same-label hidden node cannot be reconstructed
    // from an aggregate on a different endpoint.
    for (const auto& rel : nodesIR.relsInfo) {
      if (rel.matchedIdx != UINT64_MAX) continue;
      for (const auto nodePos : {rel.srcNodeIdx, rel.dstNodeIdx}) {
        if (nodePos >= nodesIR.nodesInfo.size()) return decline(__LINE__);
        const auto& node = nodesIR.nodesInfo[nodePos];
        if (node.matchedIdx != UINT64_MAX &&
            !retained.nodeUniqueNames.contains(node.uniqName)) return decline(__LINE__);
      }
    }
  }

  if (candidate.splitRelAnchor) {
    if (matchClause.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH) {
      return decline(__LINE__);
    }
    auto split = splitFillAnchorRelationship(
        indexInfo.getPatternIR(), indexInfo, clientContext->getCatalog(),
        clientContext->getTransaction(), relLabels);
    if (!split.has_value() ||
        split->anchorRelPos >= indexIR.relsInfo.size()) {
      return decline(__LINE__);
    }
    const auto& anchor = indexIR.relsInfo[split->anchorRelPos];
    if (anchor.srcNodeIdx >= indexIR.nodesInfo.size() ||
        anchor.dstNodeIdx >= indexIR.nodesInfo.size()) {
      return decline(__LINE__);
    }
    const auto localSrc = indexIR.nodesInfo[anchor.srcNodeIdx].matchedIdx;
    const auto localDst = indexIR.nodesInfo[anchor.dstNodeIdx].matchedIdx;
    if (localSrc == UINT64_MAX || localDst == UINT64_MAX ||
        localSrc >= nodesIR.nodesInfo.size() ||
        localDst >= nodesIR.nodesInfo.size()) {
      return decline(__LINE__);
    }
    const auto& srcUnique = nodesIR.nodesInfo[localSrc].uniqName;
    const auto& dstUnique = nodesIR.nodesInfo[localDst].uniqName;
    bool foundMandatoryAnchor = false;
    for (uint32_t clauseIdx = 0;
         clauseIdx < queryPart.getNumReadingClause() &&
         !foundMandatoryAnchor;
         ++clauseIdx) {
      auto* clause = queryPart.getReadingClause(clauseIdx);
      if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
        continue;
      }
      auto& anchorMatch = clause->cast<BoundMatchClause>();
      if (&anchorMatch == &matchClause ||
          anchorMatch.getMatchClauseType() != MatchClauseType::MATCH) {
        continue;
      }
      auto* collection = anchorMatch.getQueryGraphCollection();
      for (uint32_t graphIdx = 0;
           graphIdx < collection->getNumQueryGraphs() &&
           !foundMandatoryAnchor;
           ++graphIdx) {
        auto* graph = collection->getQueryGraph(graphIdx);
        for (const auto& rel : graph->getQueryRels()) {
          if (rel == nullptr || rel->getSingleEntry() == nullptr ||
              tableLabel(rel->getSingleEntry(), relLabels) !=
                  indexInfo.getTableName()) {
            continue;
          }
          const auto& relSrc = rel->getSrcNode()->getUniqueName();
          const auto& relDst = rel->getDstNode()->getUniqueName();
          foundMandatoryAnchor =
              (relSrc == srcUnique && relDst == dstUnique) ||
              (relSrc == dstUnique && relDst == srcUnique);
          if (foundMandatoryAnchor) {
            break;
          }
        }
      }
    }
    if (!foundMandatoryAnchor && currentQuery_ != nullptr) {
      for (uint32_t partIdx = 0;
           partIdx < currentQuery_->getNumQueryParts() &&
           !foundMandatoryAnchor;
           ++partIdx) {
        auto* part = currentQuery_->getQueryPartUnsafe(partIdx);
        for (uint32_t clauseIdx = 0;
             clauseIdx < part->getNumReadingClause() &&
             !foundMandatoryAnchor;
             ++clauseIdx) {
          auto* clause = part->getReadingClause(clauseIdx);
          if (clause == nullptr ||
              clause->getClauseType() != ClauseType::MATCH) {
            continue;
          }
          auto& anchorMatch = clause->cast<BoundMatchClause>();
          if (&anchorMatch == &matchClause ||
              anchorMatch.getMatchClauseType() != MatchClauseType::MATCH) {
            continue;
          }
          auto* collection = anchorMatch.getQueryGraphCollection();
          for (uint32_t graphIdx = 0;
               graphIdx < collection->getNumQueryGraphs() &&
               !foundMandatoryAnchor;
               ++graphIdx) {
            auto* graph = collection->getQueryGraph(graphIdx);
            for (const auto& rel : graph->getQueryRels()) {
              if (rel == nullptr || rel->getSingleEntry() == nullptr ||
                  tableLabel(rel->getSingleEntry(), relLabels) !=
                      indexInfo.getTableName()) {
                continue;
              }
              const auto& relSrc = rel->getSrcNode()->getUniqueName();
              const auto& relDst = rel->getDstNode()->getUniqueName();
              foundMandatoryAnchor =
                  (relSrc == srcUnique && relDst == dstUnique) ||
                  (relSrc == dstUnique && relDst == srcUnique);
              if (foundMandatoryAnchor) {
                break;
              }
            }
          }
        }
      }
    }
    if (!foundMandatoryAnchor) {
      return decline(__LINE__);
    }
  }

  if (indexInfo.fillType == FillEntryType::NODE) {
    const auto anchorIndexPos = findAnchorInIndexIR(indexInfo);
    for (const auto& rel : candidate.queryGraph->queryRels) {
      const auto relation = nodesIR.relUniqueNameToPos.find(rel->getUniqueName());
      if (relation != nodesIR.relUniqueNameToPos.end() &&
          nodesIR.relsInfo[relation->second].matchedIdx != UINT64_MAX) continue;
      // Any surviving edge needs both of its endpoints, including an edge
      // between two matched nodes that was not part of this FILL source.
      for (const auto& node : {rel->getSrcNode(), rel->getDstNode()}) {
        const auto found = nodesIR.nodeUniqNameToPos.find(node->getUniqueName());
        if (found == nodesIR.nodeUniqNameToPos.end()) continue;
        const auto boundary = nodesIR.nodesInfo[found->second].matchedIdx;
        if (boundary != UINT64_MAX && boundary != anchorIndexPos &&
            !findNodeBoundaryProperty(boundary, indexInfo, clientContext).has_value())
          return decline(__LINE__);
      }
    }
  }

  const auto matchesUndirectedQueryRel = std::any_of(
      indexIR.relsInfo.begin(), indexIR.relsInfo.end(),
      [&](const auto& rel) {
        return rel.matchedIdx != UINT64_MAX &&
               rel.matchedIdx < nodesIR.relsInfo.size() &&
               nodesIR.relsInfo[rel.matchedIdx].edgeType ==
                   EdgeType::UNDIRECTED;
      });
  const auto needsDirectionDisambiguation =
      needsDirectedSameLabelRelAnchor(matchClause, indexInfo) ||
      (indexInfo.getFillType() == FillEntryType::REL &&
       !indexInfo.isFillUndirectedRel() &&
       indexInfo.getSrcTableId() == indexInfo.getDstTableId() &&
       matchesUndirectedQueryRel);
  const auto orderedRecursiveEndpointPairs = [&] {
    const auto& source = indexInfo.getPatternIR();
    if (indexInfo.getFillType() != FillEntryType::REL ||
        indexInfo.getSourceQuery().empty() ||
        !indexInfo.getTargetColumns().empty() ||
        !indexInfo.getIndexColumnInfos().empty() ||
        source.relsInfo.size() != 1 || indexIR.relsInfo.size() != 1)
      return false;
    const auto& edge = source.relsInfo.front();
    if (edge.relType == QueryRelType::NON_RECURSIVE ||
        edge.edgeType == EdgeType::UNDIRECTED ||
        edge.srcNodeIdx >= source.nodesInfo.size() ||
        edge.dstNodeIdx >= source.nodesInfo.size() ||
        source.nodesInfo[edge.srcNodeIdx].uniqName !=
            indexInfo.getSrcNodeUniqueName() ||
        source.nodesInfo[edge.dstNodeIdx].uniqName !=
            indexInfo.getDstNodeUniqueName()) return false;
    const auto& mapped = indexIR.relsInfo.front();
    if (mapped.matchedIdx >= nodesIR.relsInfo.size() ||
        edge.srcNodeIdx >= indexIR.nodesInfo.size() ||
        edge.dstNodeIdx >= indexIR.nodesInfo.size()) return false;
    const auto& requested = nodesIR.relsInfo[mapped.matchedIdx];
    return requested.relType == edge.relType &&
        requested.edgeType == edge.edgeType &&
        indexIR.nodesInfo[edge.srcNodeIdx].matchedIdx == requested.srcNodeIdx &&
        indexIR.nodesInfo[edge.dstNodeIdx].matchedIdx == requested.dstNodeIdx;
  };
  if (needsDirectionDisambiguation &&
      !hasOrderedDerivedRelEndpoints(indexInfo, clientContext) &&
      !orderedRecursiveEndpointPairs() &&
      !queryPartHasDirectedRelAnchor(
          queryPart, matchClause, indexInfo, relLabels) &&
      !indexHasDirectionAwareSiblingColumns(clientContext, indexInfo)) {
    LOG(INFO) << "Skip rel aggregate rewrite for optional same-label edge "
              << indexInfo.getTableName()
              << ": no directed anchor or forward/reverse filled columns are "
                 "available for the edge property.";
    return decline(__LINE__);
  }

  if (matchClause.hasPredicate()) {
    for (const auto& predicate : matchClause.getConjunctivePredicates()) {
      std::function<bool(const std::shared_ptr<Expression>&)> containsSubquery =
          [&](const auto& expression) {
            if (expression == nullptr) return decline(__LINE__);
            if (expression->expressionType == ExpressionType::SUBQUERY) return true;
            for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression)) {
              if (containsSubquery(child)) return true;
            }
            return false;
          };
      // Property collectors do not expose correlated EXISTS endpoints. An
      // uncovered graph predicate can remain when its correlated inputs are
      // materialized keys or proved surviving nodes in this mandatory MATCH.
      // Keep materialized keys separate from residual bindings: the boundary
      // checks above must still reject hidden aggregated source identities.
      // Keep the original subquery in place for the planner to evaluate.
      if (containsSubquery(predicate) && !predicateCoveredByFill(
              *predicate, nodesIR, indexIR, indexInfo.getPredicateTemplates())) {
        bool retainedExists = false;
        if (indexInfo.getFillType() == FillEntryType::REL &&
            matchClause.getMatchClauseType() == MatchClauseType::MATCH) {
          try {
            if (const auto exists = extractFillExistsPredicate(*predicate, nodesIR)) {
              retainedExists = exists->srcNodePos < nodesIR.nodesInfo.size() &&
                  exists->dstNodePos < nodesIR.nodesInfo.size() &&
                  retained.nodeUniqueNames.contains(
                      nodesIR.nodesInfo[exists->srcNodePos].uniqName) &&
                  retained.nodeUniqueNames.contains(
                      nodesIR.nodesInfo[exists->dstNodePos].uniqName);
            }
          } catch (const std::exception&) {
            // Unsupported subquery shapes remain in the original query.
          }
        }
        if (!retainedExists) {
          retainedExists = provesResidualMatchExistsInputsSurvive(
              *predicate, indexInfo, indexIR, nodesIR, matchClause,
              endpointSetResidualSource);
        }
        if (!retainedExists) return decline(__LINE__);
      }
      if (validatePropertyCoverageForIndexRewrite(
              predicate, nodesIR, indexInfo, indexIR,
              &retained.nodeUniqueNames, &retained.relUniqueNames)) {
        continue;
      }
      const auto& coveredPredicates = indexInfo.getPredicateTemplates();
      if (predicateCoveredByFill(*predicate, nodesIR, indexIR,
                                 coveredPredicates)) {
        continue;
      }
      return decline(__LINE__);
    }
  }
  if (indexInfo.fillType == FillEntryType::VARIADIC_REL) {
    if (!indexInfo.getSrcNodeUniqueName().empty()) {
      // The materialization is a set of reachable endpoint pairs. It cannot
      // preserve a query's number of paths or expose the removed path value.
      if (!queryPart.hasProjectionBody()) return decline(__LINE__);
      const auto* body = queryPart.getProjectionBody();
      const auto aggregates = body->getAggregateExpressions();
      bool insensitive = body->isDistinct();
      if (!aggregates.empty()) {
        insensitive = std::all_of(aggregates.begin(),
            aggregates.end(), [&](const auto& expression) {
              if (expression->expressionType != ExpressionType::AGGREGATE_FUNCTION) return decline(__LINE__);
              const auto& aggregate = expression->template constCast<AggregateFunctionExpression>();
              return aggregate.isDistinct() && aggregate.getFunction().name == "COUNT";
            });
      }
      // When schema proves a single-direction walk functional, it is unique
      // for its endpoint pair, so the pair set keeps the path multiplicity.
      if (!insensitive) {
        const auto queryRels = matchClause.getQueryGraphCollection()->getQueryRels();
        insensitive = !indexIR.relsInfo.empty() &&
            std::all_of(indexIR.relsInfo.begin(), indexIR.relsInfo.end(), [&](const auto& rel) {
              if (rel.matchedIdx >= nodesIR.relsInfo.size()) return false;
              const auto& name = nodesIR.relsInfo[rel.matchedIdx].uniqName;
              const auto edge = std::find_if(queryRels.begin(), queryRels.end(),
                  [&](const auto& candidate) { return candidate->getUniqueName() == name; });
              return edge != queryRels.end() && (*edge)->isRecursive() &&
                  (*edge)->getDirectionType() == RelDirectionType::SINGLE &&
                  fill::functionalRelation((*edge)->getEntries(), true, *clientContext);
            });
        if (insensitive)
          LOG(INFO) << "Recursive index keeps walk multiplicity under functional schema facts: "
                    << candidate.entry->getName();
      }
      if (!insensitive) return decline(__LINE__);
      const auto retainsPath = [&](const auto& expression) {
        const auto names = collectDependentVarNames(expression);
        for (const auto& rel : indexIR.relsInfo) {
          if (rel.matchedIdx < nodesIR.relsInfo.size() &&
              names.contains(nodesIR.relsInfo[rel.matchedIdx].uniqName)) return true;
        }
        return decline(__LINE__);
      };
      if (retainsPath(matchClause.getPredicate()) ||
          retainsPath(queryPart.getProjectionBodyPredicate())) return decline(__LINE__);
      for (const auto& expressions : {body->getProjectionExpressions(),
                                      body->getGroupByExpressions(),
                                      body->getOrderByExpressions()}) {
        if (std::any_of(expressions.begin(), expressions.end(), retainsPath)) return decline(__LINE__);
      }
    }
    return true;
  }
  if (queryPart.hasProjectionBodyPredicate() &&
      !validateProjectionExpressionForIndexRewrite(
          queryPart.getProjectionBodyPredicate(), matchClause, nodesIR, indexInfo, indexIR,
          &retained.nodeUniqueNames, &retained.relUniqueNames)) {
    return decline(__LINE__);
  }
  if (!queryPart.hasProjectionBody()) {
    return decline(__LINE__);
  }
  if (queryPart.hasProjectionBodyPredicate()) {
    // WITH ..., count(DISTINCT m) AS c WHERE c > 0 refers to this part's own
    // aggregate. That subtree is not a residual read of removed bindings: every
    // aggregate must become a registered target below (or the candidate is
    // rejected), and its replacement keeps the aggregate's unique name. Check
    // only the remaining property reads of the post-aggregation predicate.
    std::unordered_set<std::string> ownAggregates;
    for (const auto& aggregate : queryPart.getProjectionBody()->getAggregateExpressions())
      ownAggregates.insert(aggregate->getUniqueName());
    expression_vector residualReads;
    std::function<void(const std::shared_ptr<Expression>&)> collect =
        [&](const std::shared_ptr<Expression>& expression) {
      if (!expression || ownAggregates.contains(expression->getUniqueName())) return;
      if (expression->expressionType == ExpressionType::AGGREGATE_FUNCTION ||
          expression->expressionType == ExpressionType::SUBQUERY ||
          expression->expressionType == ExpressionType::PROPERTY) {
        residualReads.push_back(expression);
        return;
      }
      for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
        collect(child);
    };
    collect(queryPart.getProjectionBodyPredicate());
    for (const auto& read : residualReads) {
      if (!validatePropertyCoverageForIndexRewrite(read, nodesIR, indexInfo, indexIR,
              &retained.nodeUniqueNames, &retained.relUniqueNames)) {
        return false;
      }
    }
  }
  auto* projectionBody = queryPart.getProjectionBodyUnsafe();
  for (auto& expr : projectionBody->getProjectionExpressions()) {
    if (!validateProjectionExpressionForIndexRewrite(
            expr, matchClause, nodesIR, indexInfo, indexIR,
            &retained.nodeUniqueNames, &retained.relUniqueNames)) {
      return decline(__LINE__);
    }
  }
  for (const auto& expressions : {projectionBody->getGroupByExpressions(),
                                  projectionBody->getOrderByExpressions()}) {
    for (const auto& expr : expressions) {
      if (!validateProjectionExpressionForIndexRewrite(
              expr, matchClause, nodesIR, indexInfo, indexIR,
              &retained.nodeUniqueNames, &retained.relUniqueNames)) return decline(__LINE__);
    }
  }
  for (auto& expr : projectionBody->getAggregateExpressions()) {
    // A projection can read a computed aggregate by its bound variable.
    // Validate the producer itself even when it has no inline occurrence.
    if (!validateProjectionExpressionForIndexRewrite(
            expr, matchClause, nodesIR, indexInfo, indexIR,
            &retained.nodeUniqueNames, &retained.relUniqueNames)) {
      return decline(__LINE__);
    }
  }
  // An aggregate FILL collapses graph multiplicity. Every current aggregate
  // must consume a proved replacement: weighting COUNT while leaving an
  // unrelated SUM/AVG unchanged loses the source rows counted by that value.
  const auto hasAggregateColumn = std::any_of(
      indexInfo.indexColumnInfos.begin(), indexInfo.indexColumnInfos.end(),
      [](const auto& column) {
        return column != nullptr &&
            (column->columnType == IndexColumnType::NODE_AGGREGATE ||
             column->columnType == IndexColumnType::REL_AGGREGATE ||
             column->columnType == IndexColumnType::REL_COMPUATION_WITH_AGGREGATION);
      });
  if (aggregateEndpointPresenceOnlyCandidate) return true;
  auto retainedNodes = retained.nodeUniqueNames;
  if (indexInfo.getFillType() == FillEntryType::NODE) {
    const auto anchor = findAnchorInIndexIR(indexInfo);
    if (anchor >= indexIR.nodesInfo.size() ||
        indexIR.nodesInfo[anchor].matchedIdx >= nodesIR.nodesInfo.size()) return decline(__LINE__);
    retainedNodes.insert(nodesIR.nodesInfo[indexIR.nodesInfo[anchor].matchedIdx].uniqName);
    // nodeIndexRewrite restores only endpoints of surviving relationships,
    // joined to the carrier by an actually stored primary key. Merely having
    // some property of a hidden vertex is not an identity recovery proof.
    for (const auto& rel : candidate.queryGraph->getQueryRels()) {
      const auto position = nodesIR.relUniqueNameToPos.find(rel->getUniqueName());
      if (position != nodesIR.relUniqueNameToPos.end() &&
          nodesIR.relsInfo[position->second].matchedIdx != UINT64_MAX) continue;
      for (const auto& node : {rel->getSrcNode(), rel->getDstNode()}) {
        const auto found = nodesIR.nodeUniqNameToPos.find(node->getUniqueName());
        if (found == nodesIR.nodeUniqNameToPos.end()) continue;
        const auto boundary = nodesIR.nodesInfo[found->second].matchedIdx;
        if (boundary != UINT64_MAX &&
            findNodeBoundaryProperty(boundary, indexInfo, clientContext).has_value())
          retainedNodes.insert(node->getUniqueName());
      }
    }
  }
  std::unordered_set<const Expression*> coveredExpressions;
  for (const auto& [expression, target] : propertyRewriteTargets)
    coveredExpressions.insert(expression);
  {
    // A previous WITH output is an input column of this part, even when its
    // bound object is that earlier aggregate (BI13 groups by zombieLikeCount).
    // completeKeyGroupInputsAreClosed separately rejects any earlier output
    // that depends on a binding removed here.
    const auto incoming = carriedProjectionInputs(queryPart, currentQuery_);
    coveredExpressions.insert(incoming.begin(), incoming.end());
  }
  if (!completeKeyGroupInputsAreClosed(indexInfo, indexIR, nodesIR, matchClause,
          queryPart, currentQuery_, &retainedNodes, &retained.relUniqueNames,
          &coveredExpressions, endpointSetResidualSource)) return decline(__LINE__);
  if (!hasAggregateColumn) return true;
  if (propertyRewriteTargets.empty()) return decline(__LINE__);
  // A projection FILL also carries an internal row-count state for
  // maintenance. That state is not a public aggregate materialization.
  // MIN, MAX, and COUNT(DISTINCT ...) over surviving bindings are insensitive to
  // the collapsed source multiplicity; ordinary COUNT/SUM still need their
  // explicit replacement proof. Coverage above already rejects removed inputs.
  const bool projectionOnly = hasOnlyPublicNodeProjections(indexInfo);
  const auto& aggregates = projectionBody->getAggregateExpressions();
  return std::all_of(aggregates.begin(), aggregates.end(), [&](const auto& expression) {
    if (propertyRewriteTargets.contains(expression.get())) return true;
    if (!projectionOnly || expression == nullptr ||
        expression->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
    const auto& aggregate = expression->template constCast<AggregateFunctionExpression>();
    const auto& name = aggregate.getFunction().name;
    return name == "MIN" || name == "MAX" || (aggregate.isDistinct() && name == "COUNT");
  });
}

bool RewriterV4::validateProjectionExpressionForIndexRewrite(
    const std::shared_ptr<Expression>& expr, BoundMatchClause& matchClause,
    PatternIR& nodesIR, catalog::FillIndexAuxInfo& indexInfo,
    common::PatternIR& indexIR,
    const std::unordered_set<std::string>* retainedNodeUniqueNames,
    const std::unordered_set<std::string>* retainedRelUniqueNames) {
  if (expr == nullptr) {
    return true;
  }
  if (expr->expressionType == ExpressionType::PATTERN &&
      indexInfo.fillType == FillEntryType::REL) {
    const auto& name = expr->getUniqueName();
    if (const auto node = nodesIR.nodeUniqNameToPos.find(name);
        node != nodesIR.nodeUniqNameToPos.end() &&
        nodesIR.nodesInfo[node->second].matchedIdx != UINT64_MAX) {
      return retainedNodeUniqueNames != nullptr &&
          retainedNodeUniqueNames->contains(name);
    }
    if (const auto rel = nodesIR.relUniqueNameToPos.find(name);
        rel != nodesIR.relUniqueNameToPos.end() &&
        nodesIR.relsInfo[rel->second].matchedIdx != UINT64_MAX) {
      return retainedRelUniqueNames != nullptr &&
          retainedRelUniqueNames->contains(name);
    }
  }
  if (expr->expressionType == ExpressionType::PATTERN &&
      indexInfo.fillType == FillEntryType::NODE) {
    // A NODE FILL keeps only its anchor. Rewriting a structurally identical
    // earlier MATCH must not discard a node or relationship that the current
    // WITH clause carries into a later query part (for example TCR11's
    // pathEdge1). Property expressions are handled by the coverage/deferred
    // rewrite paths below, but a projected pattern value has no equivalent on
    // the filled anchor.
    const auto& uniqueName = expr->getUniqueName();
    if (auto relIt = nodesIR.relUniqueNameToPos.find(uniqueName);
        relIt != nodesIR.relUniqueNameToPos.end() &&
        nodesIR.relsInfo[relIt->second].matchedIdx != UINT64_MAX) {
      return false;
    }
    if (auto nodeIt = nodesIR.nodeUniqNameToPos.find(uniqueName);
        nodeIt != nodesIR.nodeUniqNameToPos.end() &&
        nodesIR.nodesInfo[nodeIt->second].matchedIdx != UINT64_MAX) {
      const auto anchorIndexPos = findAnchorInIndexIR(indexInfo);
      return nodesIR.nodesInfo[nodeIt->second].matchedIdx == anchorIndexPos;
    }
  }
  if (expr->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    if (registerCountBackedAggregateTarget(expr, matchClause, nodesIR, indexInfo,
                                      indexIR, retainedNodeUniqueNames,
                                      retainedRelUniqueNames)) return true;
    if (registerAggregateRewriteTargets(expr, matchClause, nodesIR, indexInfo,
                                        indexIR)) {
      return true;
    }
    auto anchorIdx = findAnchorInIndexIR(indexInfo);
    auto anchorQueryNodeIdx = indexIR.nodesInfo[anchorIdx].matchedIdx;
    if (anchorQueryNodeIdx == UINT64_MAX &&
        indexInfo.fillType == FillEntryType::REL) {
      anchorQueryNodeIdx = 0;  // rel index — anchor may not be matched yet
    }
    if (!referencesRemovedPatternVariables(
            expr, nodesIR, anchorQueryNodeIdx, retainedNodeUniqueNames,
            retainedRelUniqueNames)) {
      return validatePropertyCoverageForIndexRewrite(expr, nodesIR, indexInfo,
                                                     indexIR,
                                                     retainedNodeUniqueNames,
                                                     retainedRelUniqueNames);
    }
    return false;
  }
  if (expr->expressionType == ExpressionType::FUNCTION &&
      expr->ptrCast<ScalarFunctionExpression>() != nullptr &&
      registerAggregateRewriteTargets(expr, matchClause, nodesIR, indexInfo,
                                      indexIR)) {
    return true;
  }
  // Scalar finalization stays online. A wrapper such as ROUND(SUM(x), 3)
  // need not itself be a materialized expression: prove and replace each
  // nested aggregate, then preserve the surrounding scalar expression.
  std::unordered_set<std::string> nestedAggregates;
  collectAggregateUniqueNames(expr, nestedAggregates);
  if (!nestedAggregates.empty()) {
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*expr))
      if (!validateProjectionExpressionForIndexRewrite(child, matchClause, nodesIR,
              indexInfo, indexIR, retainedNodeUniqueNames, retainedRelUniqueNames)) return false;
    return true;
  }
  return validatePropertyCoverageForIndexRewrite(expr, nodesIR, indexInfo,
                                                 indexIR,
                                                 retainedNodeUniqueNames,
                                                 retainedRelUniqueNames);
}

std::optional<RewriterV4::PropertyRewriteTarget>
RewriterV4::getTargetForNodeProperty(size_t queryNodePos,
                                     const std::string& propertyName,
                                     PatternIR& nodesIR,
                                     catalog::FillIndexAuxInfo& indexInfo,
                                     common::PatternIR& indexIR) {
  auto anchorQueryNodeIdx = findLocalAnchorNodePos(nodesIR, indexInfo);
  if (!anchorQueryNodeIdx.has_value()) {
    return std::nullopt;
  }
  auto indexNodePos = nodesIR.nodesInfo[queryNodePos].matchedIdx;
  if (indexNodePos == UINT64_MAX || indexNodePos >= indexIR.nodesInfo.size()) {
    return std::nullopt;
  }

  const auto& indexNodeInfo = indexIR.nodesInfo[indexNodePos];
  for (size_t i = 0; i < indexInfo.indexColumnInfos.size(); ++i) {
    const auto& info = indexInfo.indexColumnInfos[i];
    if ((info->columnType == IndexColumnType::NODE_PROPERTY ||
         info->columnType == IndexColumnType::NODE_AGGREGATE) &&
        (info->nodeUnique == indexNodeInfo.uniqName ||
         info->nodeUnique == indexNodeInfo.varName) &&
        info->propertyName == propertyName &&
        i < indexInfo.targetColumns.size()) {
      return PropertyRewriteTarget{
          nodesIR.nodesInfo[*anchorQueryNodeIdx].uniqName,
          nodesIR.nodesInfo[*anchorQueryNodeIdx].varName,
          indexInfo.targetColumns[i]};
    }
  }
  return std::nullopt;
}

std::optional<RewriterV4::PropertyRewriteTarget>
RewriterV4::getTargetForRelProperty(PropertyExpression& propExpr,
                                    const std::string& propertyName,
                                    PatternIR& nodesIR,
                                    catalog::FillIndexAuxInfo& indexInfo,
                                    common::PatternIR& indexIR) {
  auto anchorQueryNodeIdx = findLocalAnchorNodePos(nodesIR, indexInfo);
  if (indexInfo.fillType == FillEntryType::NODE &&
      !anchorQueryNodeIdx.has_value()) {
    return std::nullopt;
  }

  const auto& relUniqueName = propExpr.getVariableName();
  std::unordered_set<std::string> candidateRelNames{relUniqueName,
                                                    propExpr.getRawVariableName()};
  if (auto relIt = nodesIR.relUniqueNameToPos.find(relUniqueName);
      relIt != nodesIR.relUniqueNameToPos.end()) {
    auto indexRelPos = nodesIR.relsInfo[relIt->second].matchedIdx;
    if (indexRelPos != UINT64_MAX && indexRelPos < indexIR.relsInfo.size()) {
      candidateRelNames.insert(indexIR.relsInfo[indexRelPos].uniqName);
      candidateRelNames.insert(indexIR.relsInfo[indexRelPos].varName);
    }
  }
  for (size_t i = 0; i < indexInfo.indexColumnInfos.size(); ++i) {
    const auto& base = indexInfo.indexColumnInfos[i];
    if (base->columnType != IndexColumnType::REL_PROPERTY &&
        base->columnType != IndexColumnType::REL_AGGREGATE) {
      continue;
    }
    if (!candidateRelNames.contains(base->nodeUnique) ||
        base->propertyName != propertyName || i >= indexInfo.targetColumns.size()) {
      continue;
    }
    if (indexInfo.fillType == FillEntryType::NODE) {
      return PropertyRewriteTarget{
          nodesIR.nodesInfo[*anchorQueryNodeIdx].uniqName,
          nodesIR.nodesInfo[*anchorQueryNodeIdx].varName,
          indexInfo.targetColumns[i]};
    }
    return PropertyRewriteTarget{propExpr.getVariableName(),
                                 propExpr.getRawVariableName(),
                                 indexInfo.targetColumns[i]};
  }
  return std::nullopt;
}

std::optional<RewriterV4::PropertyRewriteTarget>
RewriterV4::getTargetForPropertyExpression(PropertyExpression& propExpr,
                                           PatternIR& nodesIR,
                                           catalog::FillIndexAuxInfo& indexInfo,
                                           common::PatternIR& indexIR) {
  const auto& varUniqueName = propExpr.getVariableName();
  const auto& propertyName = propExpr.getPropertyName();
  if (auto nodeIt = nodesIR.nodeUniqNameToPos.find(varUniqueName);
      nodeIt != nodesIR.nodeUniqNameToPos.end()) {
    return getTargetForNodeProperty(nodeIt->second, propertyName, nodesIR,
                                    indexInfo, indexIR);
  }
  if (nodesIR.relUniqueNameToPos.contains(varUniqueName)) {
    return getTargetForRelProperty(propExpr, propertyName, nodesIR, indexInfo,
                                   indexIR);
  }
  return std::nullopt;
}

bool RewriterV4::validatePropertyCoverageForIndexRewrite(
    const std::shared_ptr<Expression>& rootExpr, PatternIR& nodesIR,
    catalog::FillIndexAuxInfo& indexInfo, common::PatternIR& indexIR,
    const std::unordered_set<std::string>* retainedNodeUniqueNames,
    const std::unordered_set<std::string>* retainedRelUniqueNames) {
  if (!rootExpr || rootExpr->expressionType == ExpressionType::PATTERN) {
    return true;
  }
  if (indexInfo.fillType == FillEntryType::VARIADIC_REL) {
    return true;
  }
  if (indexInfo.fillType == FillEntryType::REL &&
      !validateRetainedVariablesForRelIndexRewrite(rootExpr, nodesIR,
                                                   retainedRelUniqueNames)) {
    return false;
  }

  auto anchorIdx = findAnchorInIndexIR(indexInfo);
  auto anchorQueryNodeIdx = indexIR.nodesInfo[anchorIdx].matchedIdx;
  if (anchorQueryNodeIdx == UINT64_MAX) {
    if (indexInfo.fillType == FillEntryType::REL) {
      anchorQueryNodeIdx = 0;
    } else {
      return false;
    }
  }

  PropertyExprCollector propCollector;
  propCollector.visit(rootExpr);
  for (auto& prop : propCollector.getPropertyExprs()) {
    if (!prop || prop->expressionType != ExpressionType::PROPERTY) {
      continue;
    }
    auto* propExpr = prop->ptrCast<PropertyExpression>();
    if (propExpr == nullptr || isInternalPatternProperty(*propExpr)) {
      continue;
    }
    const auto& varUniqueName = propExpr->getVariableName();
    if (auto it = nodesIR.nodeUniqNameToPos.find(varUniqueName); it != nodesIR.nodeUniqNameToPos.end()) {
      if (indexInfo.fillType == FillEntryType::REL &&
          retainedNodeUniqueNames != nullptr &&
          retainedNodeUniqueNames->contains(varUniqueName)) {
        continue;
      }
      auto queryNodePos = it->second;
      if (indexInfo.fillType == FillEntryType::NODE &&
          queryNodePos == anchorQueryNodeIdx) {
        continue;
      }
      if (nodesIR.nodesInfo[queryNodePos].matchedIdx != UINT64_MAX) {
        auto target = getTargetForNodeProperty(
            queryNodePos, propExpr->getPropertyName(), nodesIR, indexInfo,
            indexIR);
        if (!target.has_value()) {
          if (retainedNodeUniqueNames != nullptr &&
              retainedNodeUniqueNames->contains(varUniqueName)) {
            continue;
          }
          return false;
        }
        propertyRewriteTargets[prop.get()] = std::move(*target);
        expressionsToRewrite.insert({varUniqueName, prop});
      }
      continue;
    }
    if (auto relIt = nodesIR.relUniqueNameToPos.find(varUniqueName);
        relIt != nodesIR.relUniqueNameToPos.end()) {
      if (nodesIR.relsInfo[relIt->second].matchedIdx == UINT64_MAX) {
        continue;
      }
      auto target = getTargetForRelProperty(
          *propExpr, propExpr->getPropertyName(), nodesIR, indexInfo, indexIR);
      if (!target.has_value()) {
        if (retainedRelUniqueNames != nullptr &&
            retainedRelUniqueNames->contains(varUniqueName)) {
          continue;
        }
        return false;
      }
      propertyRewriteTargets[prop.get()] = std::move(*target);
      expressionsToRewrite.insert({varUniqueName, prop});
      continue;
    }
    // Not in main query graph (e.g. subquery) — ignore.
  }
  return true;
}

bool RewriterV4::validatePropertyCoverageForIndexRewrite(
    const expression_vector& exprs, PatternIR& nodesIR,
    catalog::FillIndexAuxInfo& indexInfo, common::PatternIR& indexIR) {
  for (auto& expr : exprs) {
    if (!validatePropertyCoverageForIndexRewrite(expr, nodesIR, indexInfo,
                                                 indexIR)) {
      return false;
    }
  }
  return true;
}

}  // namespace binder
}  // namespace neug
