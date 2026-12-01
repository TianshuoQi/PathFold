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


// Internal to the RewriterV4 translation units (rewriter_v4*.cpp): types and
// helpers shared by more than one of them. Not part of any public API.
#pragma once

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
#include "neug/compiler/binder/rewriter/rewriter_v4.h"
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

using namespace neug::common;
using namespace neug::catalog;
namespace neug {
namespace binder {
namespace rewriter_v4_detail {

using RelLabelMap = std::unordered_map<table_id_t, std::string>;

using ExpressionRewriteRule = std::function<bool(std::shared_ptr<Expression>&)>;

struct OrderedRecursiveCoverage {
  std::shared_ptr<NodeExpression> src;
  std::shared_ptr<NodeExpression> dst;
  std::vector<catalog::TableCatalogEntry*> tables;
};

struct RecursiveEndpointEdge {
  size_t position;
  QueryRelType type;
  RelDirectionType direction;
  uint64_t lowerBound, upperBound;
  PathSemantic semantic;
  std::vector<table_id_t> tables, stepTables, nodeTables, nodeCopyTables;
  bool operator==(const RecursiveEndpointEdge&) const = default;
};

struct SplitRelPattern {
  PatternIR interactionPattern;
  size_t anchorRelPos;
};

std::string tableLabel(const catalog::TableCatalogEntry* entry,
                       const RelLabelMap& labels);

std::shared_ptr<Expression> deepCopyShared(
    const std::shared_ptr<Expression>& expr);

std::string deferredPropertyKey(const std::string& variableName,
                                const std::string& propertyName);

std::string canonicalizePredicateForMatchedIndex(const Expression& predicate,
                                                 const PatternIR& queryIR,
                                                 const PatternIR& indexIR);

bool predicateCoveredByFill(
    const Expression& predicate, const PatternIR& queryIR,
    const PatternIR& indexIR,
    const std::vector<std::string>& coveredPredicateTemplates);

bool provesPublicIdentityRowCount(const FillIndexAuxInfo& info, size_t column,
                                  main::ClientContext* context,
                                  bool allowSingleStageCompatibility = false);

bool hasOnlyPublicNodeProjections(const FillIndexAuxInfo& indexInfo);

bool isPublicRowCount(const FillIndexAuxInfo& info, size_t column);

bool sameCountProperty(const std::shared_ptr<Expression>& left,
                       const std::shared_ptr<Expression>& right);

bool matchesCountProduct(const std::shared_ptr<Expression>& expression,
                         const expression_vector& factors);

std::shared_ptr<PropertyExpression> makeFillPropertyExpressionImpl(
    catalog::TableCatalogEntry* fillTableEntry, table_id_t fillTableId,
    const std::string& varUniqueName, const std::string& rawVariableName,
    const std::string& propertyName);

std::shared_ptr<VariableExpression> makeProjectionAliasReference(
    const Expression& projectedExpr, const std::string& alias);

std::shared_ptr<AggregateFunctionExpression> makeValueAggregateExpression(
    main::ClientContext* clientContext, std::shared_ptr<Expression> child,
    const std::string& alias, const std::string& parsedName,
    std::vector<std::string> rawNameVariables,
    const std::string& functionName = "SUM", bool isDistinct = false);

std::shared_ptr<Expression> makeZeroIfNullExpression(
    Binder* binder, std::shared_ptr<Expression> expr);

std::shared_ptr<BoundJoinHintNode> makeFillAnchorJoinHint(
    const QueryGraphCollection& collection,
    const std::shared_ptr<NodeExpression>& anchor);

bool endsWith(const std::string& value, const std::string& suffix);

std::optional<std::pair<std::string, std::string>>
directionAwareCounterpartColumns(const catalog::TableCatalogEntry& tableEntry,
                                 const std::string& propertyName);

std::shared_ptr<Expression> makeDirectionAwareRelPropertyExpression(
    Binder* binder, catalog::TableCatalogEntry* fillTableEntry,
    table_id_t fillTableID, const std::string& varUniqueName,
    const std::string& rawVariableName, const std::string& propertyName,
    const std::string& forwardPropertyName,
    const std::string& reversePropertyName, bool directionAwareSameLabelRel,
    const std::shared_ptr<RelExpression>& targetRel,
    const std::string& directionReferenceNodeUniqueName,
    const std::string& directionReferenceNodeRawName);

void rewriteExpressionTree(std::shared_ptr<Expression>& expr,
                           const ExpressionRewriteRule& rule);

std::unordered_set<std::string> collectDependentVarNames(
    const std::shared_ptr<Expression>& expr);

void collectAggregateUniqueNames(const std::shared_ptr<Expression>& expr,
                                 std::unordered_set<std::string>& out);

bool isInternalPatternProperty(const PropertyExpression& propExpr);

bool referencesRemovedPatternVariables(
    const std::shared_ptr<Expression>& expr, PatternIR& nodesIR,
    uint64_t anchorQueryNodeIdx,
    const std::unordered_set<std::string>* retainedNodeUniqueNames = nullptr,
    const std::unordered_set<std::string>* retainedRelUniqueNames = nullptr);

void addRelAndEndpoints(QueryGraph& graph,
                        const std::shared_ptr<RelExpression>& rel);

bool nodeHasTableID(const std::shared_ptr<NodeExpression>& node,
                    uint32_t tableID);

std::vector<std::shared_ptr<NodeExpression>> collectMatchedFillEndpointNodes(
    const QueryGraph& patternGraph, const catalog::FillIndexAuxInfo& indexInfo,
    const std::vector<NodeInfo>& indexNodesInfo);

std::optional<OrderedRecursiveCoverage> orderedRecursiveCoverage(
    const catalog::FillIndexAuxInfo& info, const PatternIR& matched,
    const QueryGraph& query, main::ClientContext* context);

bool hasOrderedDerivedRelEndpoints(const catalog::FillIndexAuxInfo& info,
                                   main::ClientContext* context);

bool sourceDirectionsCoverMatchedRows(const PatternIR& source,
                                      const PatternIR& query,
                                      main::ClientContext* context);

bool hasEndpointSetContract(const FillIndexAuxInfo& info);

bool hasRecursiveEndpointContract(const FillIndexAuxInfo& info);

std::optional<RecursiveEndpointEdge> recursiveEndpointEdge(
    const RelExpression& edge, size_t position);

std::optional<std::vector<RecursiveEndpointEdge>> recursiveEndpointSource(
    const FillIndexAuxInfo& info, main::ClientContext* context);

bool matchesRecursiveEndpointSource(const FillIndexAuxInfo& info,
                                    const PatternIR& matchedIndex,
                                    const PatternIR& queryIR,
                                    const BoundMatchClause& match,
                                    main::ClientContext* context);

std::unordered_set<const Expression*> carriedProjectionInputs(
    const NormalizedQueryPart& part, const NormalizedSingleQuery* wholeQuery);

std::optional<SplitRelPattern> splitFillAnchorRelationship(
    const PatternIR& fullPattern, const catalog::FillIndexAuxInfo& indexInfo,
    catalog::Catalog* catalog, const transaction::Transaction* transaction,
    const RelLabelMap& relLabels);

size_t findAnchorInIndexIR(const catalog::FillIndexAuxInfo& indexInfo);

std::optional<std::pair<std::string, std::string>> findNodeBoundaryProperty(
    size_t indexNodePos, const catalog::FillIndexAuxInfo& indexInfo,
    main::ClientContext* context);

void filterAllowedRewriteTargets(std::vector<IndexCatalogEntry*>& indexEntries);

}  // namespace rewriter_v4_detail
}  // namespace binder
}  // namespace neug
