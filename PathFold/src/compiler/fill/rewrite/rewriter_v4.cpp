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
#include <mutex>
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
#include "neug/compiler/binder/rewriter/rewrite_stage_profile.h"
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

namespace {

// An indexed aggregate can make the preceding DISTINCT the dominant work.
// Remove it only when one projected vertex functionally determines every
// binding in a single mandatory MATCH tree. Schema multiplicity, not a
// relation name or the current data, proves each outward hop has at most one
// match. A predicate can only discard rows and preserves that uniqueness.
bool removeSchemaProvenLeadingDistinct(NormalizedSingleQuery& query) {
  if (query.getNumQueryParts() != 2) return false;
  auto* part = query.getQueryPartUnsafe(0);
  if (part->hasUpdatingClause() || part->hasProjectionBodyPredicate() ||
      part->getNumReadingClause() != 1 || !part->hasProjectionBody() ||
      part->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
    return false;
  auto* body = part->getProjectionBodyUnsafe();
  const auto projections = body->getProjectionExpressions();
  if (!body->isDistinct() || projections.size() != 2 ||
      body->hasAggregateExpressions() || body->hasOrderByExpressions() ||
      body->hasSkipOrLimit() || !body->getGroupByExpressions().empty() ||
      !ExpressionUtil::isNodePattern(*projections[0]) ||
      !ExpressionUtil::isNodePattern(*projections[1]))
    return false;
  const auto& match = part->getReadingClause(0)->constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
      match.getQueryGraphCollection()->getNumQueryGraphs() != 1)
    return false;
  const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
  const auto count = graph->getNumQueryNodes();
  if (count < 2 || graph->getNumQueryRels() + 1 != count) return false;
  std::vector<std::string> names(count);
  std::unordered_map<std::string, size_t> positions;
  for (size_t i = 0; i < count; ++i) {
    const auto& node = graph->getQueryNode(i);
    if (node->getNumEntries() != 1) return false;
    names[i] = node->getUniqueName();
    if (!positions.emplace(names[i], i).second) return false;
  }
  std::vector<std::vector<std::pair<size_t, const RelExpression*>>> links(count);
  for (const auto& rel : graph->getQueryRels()) {
    if (rel->isRecursive() || rel->getDirectionType() != RelDirectionType::SINGLE ||
        rel->getEntries().size() != 1 ||
        rel->getEntries()[0]->getType() != CatalogEntryType::REL_TABLE_ENTRY)
      return false;
    const auto source = positions.find(rel->getSrcNode()->getUniqueName());
    const auto destination = positions.find(rel->getDstNode()->getUniqueName());
    if (source == positions.end() || destination == positions.end() ||
        source->second == destination->second)
      return false;
    links[source->second].emplace_back(destination->second, rel.get());
    links[destination->second].emplace_back(source->second, rel.get());
  }
  for (const auto& projection : projections) {
    const auto root = positions.find(projection->getUniqueName());
    if (root == positions.end()) continue;
    std::vector<bool> visited(count, false);
    std::vector<size_t> pending{root->second};
    visited[root->second] = true;
    bool functional = true;
    while (!pending.empty() && functional) {
      const auto at = pending.back();
      pending.pop_back();
      for (const auto& [next, rel] : links[at]) {
        if (visited[next]) continue;
        const auto direction = rel->getSrcNode()->getUniqueName() == names[at]
            ? RelDataDirection::FWD : RelDataDirection::BWD;
        const auto* entry = rel->getEntries()[0];
        if (!entry->constCast<RelTableCatalogEntry>().isSingleMultiplicity(direction)) {
          functional = false;
          break;
        }
        visited[next] = true;
        pending.push_back(next);
      }
    }
    if (functional && std::all_of(visited.begin(), visited.end(),
                                  [](bool value) { return value; })) {
      body->setDistinct(false);
      VLOG(1) << "Removed schema-proven functional DISTINCT in indexed query";
      return true;
    }
  }
  return false;
}

// A projection FILL admits at most one source row per key and stores the
// column type's zero value for a key without one (FILL output, DELETE
// maintenance and vertices inserted later alike). An equality between a
// public projection of the anchor and a non-NULL literal that differs from
// that zero value and from the declared default therefore already implies a
// nonzero row count, so the row-count presence conjunct is redundant. It is
// not harmless: a second conjunct moves the filter behind an expansion in
// GOpt (BI11 expands KNOWS from every (a,b) row before testing c's country).
// Only STRING and integer columns are handled; anything else keeps the guard.
static bool literalImpliesProjectionRow(const FillIndexAuxInfo& info,
                                        catalog::TableCatalogEntry* table,
                                        const std::string& anchorUniqueName,
                                        const Expression& conjunct) {
  if (table == nullptr || conjunct.expressionType != ExpressionType::EQUALS ||
      conjunct.getNumChildren() != 2) return false;
  for (size_t side = 0; side < 2; ++side) {
    const auto& property = conjunct.getChild(side);
    const auto& literal = conjunct.getChild(1 - side);
    if (property->expressionType != ExpressionType::PROPERTY ||
        literal->expressionType != ExpressionType::LITERAL) continue;
    const auto& read = property->constCast<PropertyExpression>();
    if (read.getVariableName() != anchorUniqueName) continue;
    const auto name = read.getPropertyName();
    bool projected = false;
    for (size_t i = 0; i < info.getTargetColumns().size(); ++i) {
      projected |= info.getTargetColumns()[i] == name &&
          !name.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
          !name.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) &&
          i < info.getIndexColumnInfos().size() &&
          info.getIndexColumnInfos()[i] != nullptr &&
          info.getIndexColumnInfos()[i]->columnType == IndexColumnType::NODE_PROPERTY;
    }
    if (!projected || !table->containsProperty(name)) continue;
    const auto& definition = table->getProperty(name);
    const auto& type = definition.getType();
    switch (type.getLogicalTypeID()) {
    case LogicalTypeID::STRING:
    case LogicalTypeID::INT64:
    case LogicalTypeID::INT32:
    case LogicalTypeID::INT16:
    case LogicalTypeID::INT8:
    case LogicalTypeID::UINT64:
    case LogicalTypeID::UINT32:
    case LogicalTypeID::UINT16:
    case LogicalTypeID::UINT8:
      break;
    default:
      continue;
    }
    const auto value = literal->constCast<LiteralExpression>().getValue();
    if (value.isNull() || value.getDataType() != type ||
        value == Value::createDefaultValue(type)) continue;
    if (definition.defaultExpr != nullptr) {
      if (definition.defaultExpr->getExpressionType() != ExpressionType::LITERAL) continue;
      const auto declared =
          definition.defaultExpr->constCast<parser::ParsedLiteralExpression>().getValue();
      if (!declared.isNull() && (declared == value || declared.toString() == value.toString()))
        continue;
    }
    return true;
  }
  return false;
}

struct RewriteMatchPreRewriteInfo {
  std::unordered_set<std::string> beforePatternUniques;
  std::unordered_map<std::string, std::string> uniqueToRawVar;
  std::unordered_set<std::string> projectedPatternUniques;
};

static RewriteMatchPreRewriteInfo collectPreRewriteInfo(
    BoundMatchClause& matchClause, NormalizedQueryPart& queryPart) {
  RewriteMatchPreRewriteInfo info;

  if (const auto* collection = matchClause.getQueryGraphCollection();
      collection != nullptr) {
    const auto nodes = collection->getQueryNodes();
    const auto relationships = collection->getQueryRels();
    info.beforePatternUniques.reserve(nodes.size() + relationships.size());
    for (auto& n : nodes) {
      if (n == nullptr) {
        continue;
      }
      info.beforePatternUniques.insert(n->getUniqueName());
      info.uniqueToRawVar.emplace(n->getUniqueName(), n->getVariableName());
    }
    for (const auto& rel : relationships) {
      if (rel == nullptr) {
        continue;
      }
      info.beforePatternUniques.insert(rel->getUniqueName());
      info.uniqueToRawVar.emplace(rel->getUniqueName(),
                                  rel->getVariableName());
    }
  }

  if (queryPart.hasProjectionBody()) {
    auto* body = queryPart.getProjectionBodyUnsafe();
    for (auto& expr : body->getProjectionExpressions()) {
      if (expr != nullptr && ExpressionUtil::isNodePattern(*expr)) {
        auto* node = expr->ptrCast<NodeExpression>();
        if (node != nullptr) {
          info.projectedPatternUniques.insert(node->getUniqueName());
        }
      }
    }
  }

  return info;
}

static std::unordered_set<std::string> computeRemovedPatternUniques(
    BoundMatchClause& matchClause,
    const std::unordered_set<std::string>& beforePatternUniques) {
  std::unordered_set<std::string> afterPatternUniques;
  if (const auto* collection = matchClause.getQueryGraphCollection();
      collection != nullptr) {
    const auto nodes = collection->getQueryNodes();
    const auto relationships = collection->getQueryRels();
    afterPatternUniques.reserve(nodes.size() + relationships.size());
    for (auto& n : nodes) {
      if (n == nullptr) {
        continue;
      }
      afterPatternUniques.insert(n->getUniqueName());
    }
    for (const auto& rel : relationships) {
      if (rel != nullptr) {
        afterPatternUniques.insert(rel->getUniqueName());
      }
    }
  }

  std::unordered_set<std::string> removed;
  for (auto& u : beforePatternUniques) {
    if (!afterPatternUniques.contains(u)) {
      removed.insert(u);
    }
  }
  return removed;
}

static void prunePredicatesForRemovedPatterns(
    BoundMatchClause& matchClause,
    const std::unordered_set<std::string>& removedPatternUniqueNames,
    const std::vector<std::string>& coveredPredicateTemplates,
    const PatternIR& queryIR, const PatternIR& indexIR,
    ExpressionBinder* expressionBinder) {
  if (removedPatternUniqueNames.empty() || !matchClause.hasPredicate() ||
      expressionBinder == nullptr) {
    return;
  }
  std::shared_ptr<Expression> retainedPredicate;
  for (auto& conjunct : matchClause.getConjunctivePredicates()) {
    auto dependencies = collectDependentVarNames(conjunct);
    const auto referencesRemovedPattern = std::any_of(
        dependencies.begin(), dependencies.end(), [&](const auto& dependency) {
          return removedPatternUniqueNames.contains(dependency);
        });
    const auto coveredByFill = predicateCoveredByFill(
        *conjunct, queryIR, indexIR, coveredPredicateTemplates);
    // DependentVarNameCollector does not expose correlated EXISTS endpoints.
    // A structurally proved graph predicate is supplied by the materialized
    // input even when that collector reports no removed variables.
    const auto graphPredicate = canonicalizePredicateForMatchedIndex(
        *conjunct, queryIR, indexIR).starts_with("@exists-fill-v1:");
    if (coveredByFill && (referencesRemovedPattern || graphPredicate)) {
      continue;
    }
    retainedPredicate = expressionBinder->combineBooleanExpressions(
        ExpressionType::AND, std::move(retainedPredicate), conjunct);
  }
  matchClause.setPredicate(std::move(retainedPredicate));
}

// Prove predicates on the actual returned endpoint identities. Flattened
// predicate templates also contain OPTIONAL conditions, which need not hold
// on an emitted zero-count or NULL-extended source row.
static std::set<std::string> mandatoryDerivedEndpointPredicates(
    const FillIndexAuxInfo& info, main::ClientContext& context) {
  if (!hasOrderedDerivedRelEndpoints(info, &context)) return {};
  try {
    const auto bound = boundFillSource(info, context);
    if (!bound) return {};
    const auto& regular = bound->constCast<BoundRegularQuery>();
    if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
        !regular.getPreQueryExprs().empty() || regular.getPostSingleQuery()) return {};
    const auto* query = regular.getSingleQuery(0);
    if (query->getNumQueryParts() == 0) return {};
    const auto* first = query->getQueryPart(0);
    const auto* last = query->getQueryPart(query->getNumQueryParts() - 1);
    if (first->getNumReadingClause() != 1 || !last->hasProjectionBody() ||
        first->getReadingClause(0)->getClauseType() != ClauseType::MATCH) return {};
    const auto& match = first->getReadingClause(0)->constCast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
        match.getQueryGraphCollection()->getNumQueryGraphs() != 1) return {};
    const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
    const auto relationships = graph->getQueryRels();
    if (std::any_of(relationships.begin(), relationships.end(),
                    [](const auto& rel) { return rel->isRecursive(); })) return {};
    const auto identity = [&](const std::shared_ptr<Expression>& expression,
                              table_id_t table) -> std::string {
      std::string name;
      if (expression->expressionType == ExpressionType::PATTERN &&
          expression->getDataType().getLogicalTypeID() == LogicalTypeID::NODE) {
        name = expression->getUniqueName();
      } else if (expression->expressionType == ExpressionType::PROPERTY) {
        const auto& property = expression->constCast<PropertyExpression>();
        if (!property.isSingleLabel() || !property.isPrimaryKey(table)) return {};
        name = property.getVariableName();
      } else return {};
      if (!graph->containsQueryNode(name) ||
          !graph->getQueryNode(name)->getTableIDsSet().contains(table)) return {};
      return name;
    };
    const auto outputs = last->getProjectionBody()->getProjectionExpressions();
    if (outputs.size() < 2) return {};
    const auto src = identity(outputs[0], info.getSrcTableId());
    const auto dst = identity(outputs[1], info.getDstTableId());
    if (src.empty() || dst.empty() || src == dst) return {};
    for (uint32_t i = 0; i < query->getNumQueryParts(); ++i) {
      const auto* part = query->getQueryPart(i);
      if (part->hasUpdatingClause() || !part->hasProjectionBody() ||
          (i != 0 && part->hasReadingClause())) return {};
      const auto* body = part->getProjectionBody();
      if (body->hasOrderByExpressions() || body->hasSkipOrLimit()) return {};
      const auto containsKeys = [&](const auto& expressions) {
        bool source = false, destination = false;
        for (const auto& expression : expressions) {
          source |= identity(expression, info.getSrcTableId()) == src;
          destination |= identity(expression, info.getDstTableId()) == dst;
        }
        return source && destination;
      };
      // Projection/WHERE/DISTINCT can discard input rows but cannot fabricate
      // endpoint identities. Grouped aggregates must retain both keys so an
      // empty input cannot produce a new global-aggregate row.
      if (!containsKeys(body->getProjectionExpressions()) ||
          (body->hasAggregateExpressions() && !containsKeys(body->getGroupByExpressions())))
        return {};
    }
    IndexPredicateBindings bindings{{src, "endpoint:0"}, {dst, "endpoint:1"}};
    std::set<std::string> result;
    for (const auto& predicate : match.getConjunctivePredicates()) {
      if (const auto key = makeIndexPredicateKey(*predicate, bindings)) result.insert(*key);
    }
    return result;
  } catch (const std::exception&) {
    return {};
  }
}

static void pruneGuaranteedDerivedEndpointPredicates(
    BoundMatchClause& match, const FillIndexAuxInfo& primary,
    const std::set<table_id_t>& expectedTables, main::ClientContext& context,
    ExpressionBinder& expressionBinder) {
  if (match.getMatchClauseType() != MatchClauseType::MATCH || !match.hasPredicate() ||
      expectedTables.empty() || !hasOrderedDerivedRelEndpoints(primary, &context)) return;
  auto* catalog = context.getCatalog();
  const auto entries = catalog->getExtendedIndexEntries(context.getTransaction());
  for (const auto& rel : match.getQueryGraphCollection()->getQueryRels()) {
    if (!match.hasPredicate()) return;
    if (rel->isRecursive() || rel->getDirectionType() != RelDirectionType::SINGLE ||
        rel->getSrcNodeName() == rel->getDstNodeName()) continue;
    const auto labels = rel->getTableIDs();
    if (std::set<table_id_t>(labels.begin(), labels.end()) != expectedTables) continue;
    std::optional<std::set<std::string>> guaranteed;
    bool complete = true;
    for (const auto* table : rel->getEntries()) {
      bool found = false;
      for (const auto* entry : entries) {
        const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
        if (info.getFillType() != FillEntryType::REL ||
            info.getTableName() != table->getName()) continue;
        found = true;
        auto keys = catalog->isExtendedIndexBuilding(entry->getName())
            ? std::set<std::string>{} : mandatoryDerivedEndpointPredicates(info, context);
        if (!guaranteed) guaranteed = std::move(keys);
        else std::erase_if(*guaranteed, [&](const auto& key) { return !keys.contains(key); });
      }
      complete &= found;
    }
    if (!complete || !guaranteed || guaranteed->empty()) continue;
    // This exact mandatory clause scans every proved physical branch. Do not
    // propagate the guarantee into OPTIONAL or through another query part.
    IndexPredicateBindings bindings{{rel->getSrcNodeName(), "endpoint:0"},
                                     {rel->getDstNodeName(), "endpoint:1"}};
    std::shared_ptr<Expression> retained;
    for (const auto& predicate : match.getConjunctivePredicates()) {
      const auto key = makeIndexPredicateKey(*predicate, bindings);
      if (key && guaranteed->contains(*key)) continue;
      retained = expressionBinder.combineBooleanExpressions(
          ExpressionType::AND, std::move(retained), predicate);
    }
    match.setPredicate(std::move(retained));
  }
}

static bool sameNodeAggregateColumnDefinition(
    const std::shared_ptr<catalog::IndexColnumInfo>& lhs,
    const std::shared_ptr<catalog::IndexColnumInfo>& rhs) {
  if (lhs != nullptr && rhs != nullptr &&
      lhs->columnType == catalog::IndexColumnType::REL_AGGREGATE &&
      rhs->columnType == catalog::IndexColumnType::REL_AGGREGATE) {
    const auto* l = dynamic_cast<catalog::RelIndexColnumInfo*>(lhs.get());
    const auto* r = dynamic_cast<catalog::RelIndexColnumInfo*>(rhs.get());
    return l != nullptr && r != nullptr && l->nameTemplate == r->nameTemplate;
  }
  if (lhs == nullptr || rhs == nullptr ||
      lhs->columnType != catalog::IndexColumnType::NODE_AGGREGATE ||
      rhs->columnType != catalog::IndexColumnType::NODE_AGGREGATE ||
      lhs->propertyName != rhs->propertyName) {
    return false;
  }
  auto* lhsAggregate =
      dynamic_cast<catalog::NodeAggregationIndexColnumInfo*>(lhs.get());
  auto* rhsAggregate =
      dynamic_cast<catalog::NodeAggregationIndexColnumInfo*>(rhs.get());
  return lhsAggregate != nullptr && rhsAggregate != nullptr &&
         lhsAggregate->aggregateFuncName == rhsAggregate->aggregateFuncName &&
         lhsAggregate->nameTemplate == rhsAggregate->nameTemplate;
}

static bool sameNodeAggregateIndexExceptAnchorLabel(
    const catalog::FillIndexAuxInfo& lhs,
    const catalog::FillIndexAuxInfo& rhs, catalog::Catalog* catalog,
    const transaction::Transaction* transaction, const RelLabelMap& relLabels,
    main::ClientContext* context) {
  const auto traceReject = [&](std::string_view reason) {
    VLOG(1) << "Multi-label aggregate group rejected "
            << lhs.getTableName() << " + " << rhs.getTableName() << ": "
            << reason;
    return false;
  };
  // Each physical-label member hashes its own source query into the private
  // row-count name. That storage detail must not split an otherwise identical
  // public aggregate family; the column definitions are still checked below.
  const auto& lhsTargets = lhs.getTargetColumns();
  const auto& rhsTargets = rhs.getTargetColumns();
  const bool sameTargets = std::equal(
      lhsTargets.begin(), lhsTargets.end(), rhsTargets.begin(), rhsTargets.end(),
      [](const auto& left, const auto& right) {
        return left == right ||
               (left.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
                right.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX));
      });
  if (lhs.getFillType() != rhs.getFillType() ||
      (lhs.getFillType() != catalog::FillEntryType::NODE &&
       lhs.getFillType() != catalog::FillEntryType::REL) ||
      !sameTargets ||
      lhs.getPredicateTemplates() != rhs.getPredicateTemplates()) {
    return traceReject("fill type or target columns differ");
  }
  const bool derivedFamily = hasOrderedDerivedRelEndpoints(lhs, context);
  if (derivedFamily != hasOrderedDerivedRelEndpoints(rhs, context)) {
    return traceReject("derived and existing relationship carriers differ");
  }
  if (derivedFamily) {
    if (hasRecursiveEndpointContract(lhs)) {
      const auto left = recursiveEndpointSource(lhs, context);
      const auto right = recursiveEndpointSource(rhs, context);
      if (!left || !right || *left != *right)
        return traceReject("recursive source contracts differ");
    }
    const auto existsKeys = [](const auto& info) {
      std::vector<std::string> keys;
      for (const auto& predicate : info.getExistsPredicates())
        keys.push_back(fillExistsPredicateKey(predicate));
      std::sort(keys.begin(), keys.end());
      return keys;
    };
    if (existsKeys(lhs) != existsKeys(rhs))
      return traceReject("derived family correlated predicates differ");
  }
  if (lhs.getFillType() == catalog::FillEntryType::REL && !derivedFamily) {
    auto* lhsTable = catalog::resolveFillTargetTable(lhs, *context);
    auto* rhsTable = catalog::resolveFillTargetTable(rhs, *context);
    if (lhsTable == nullptr || rhsTable == nullptr ||
        tableLabel(lhsTable, relLabels) != tableLabel(rhsTable, relLabels) ||
        lhs.getDstTableId() != rhs.getDstTableId()) {
      return traceReject("relationship groups or destination labels differ");
    }
  }
  const auto& lhsColumns = lhs.getIndexColumnInfos();
  const auto& rhsColumns = rhs.getIndexColumnInfos();
  if (lhsColumns.size() != rhsColumns.size()) {
    return traceReject("index column counts differ");
  }
  for (size_t i = 0; i < lhsColumns.size(); ++i) {
    if (!sameNodeAggregateColumnDefinition(lhsColumns[i], rhsColumns[i])) {
      return traceReject("aggregate column definitions differ");
    }
  }

  const auto& lhsPattern = lhs.getPatternIR();
  const auto& rhsPattern = rhs.getPatternIR();
  if (lhsPattern.nodesInfo.size() != rhsPattern.nodesInfo.size() ||
      lhsPattern.relsInfo.size() != rhsPattern.relsInfo.size()) {
    return traceReject("pattern sizes differ");
  }
  const auto lhsAnchor = findAnchorInIndexIR(lhs);
  const auto rhsAnchor = findAnchorInIndexIR(rhs);
  if (lhsAnchor != rhsAnchor || lhsAnchor >= lhsPattern.nodesInfo.size()) {
    return traceReject("anchor positions differ");
  }
  std::set<size_t> partitionPositions{lhsAnchor};
  if (derivedFamily) {
    const auto lhsDst = lhsPattern.nodeUniqNameToPos.at(lhs.getDstNodeUniqueName());
    const auto rhsDst = rhsPattern.nodeUniqNameToPos.at(rhs.getDstNodeUniqueName());
    if (lhsDst != rhsDst) return traceReject("ordered destination positions differ");
    partitionPositions.insert(lhsDst);
  }
  for (size_t i = 0; i < lhsPattern.nodesInfo.size(); ++i) {
    const auto& lhsNode = lhsPattern.nodesInfo[i];
    const auto& rhsNode = rhsPattern.nodesInfo[i];
    if (lhsNode.varName != rhsNode.varName ||
        (!partitionPositions.contains(i) &&
         !PatternIR::labelsEqual(lhsNode.nodeLabels, rhsNode.nodeLabels))) {
      return traceReject("non-anchor node definitions differ");
    }
  }
  for (size_t i = 0; i < lhsPattern.relsInfo.size(); ++i) {
    const auto& lhsRel = lhsPattern.relsInfo[i];
    const auto& rhsRel = rhsPattern.relsInfo[i];
    if (lhsRel.varName != rhsRel.varName ||
        lhsRel.srcNodeIdx != rhsRel.srcNodeIdx ||
        lhsRel.dstNodeIdx != rhsRel.dstNodeIdx ||
        lhsRel.edgeType != rhsRel.edgeType ||
        lhsRel.relType != rhsRel.relType) {
      return traceReject("relationship topology differs");
    }
    std::vector<std::string> lhsLabels;
    std::vector<std::string> rhsLabels;
    for (const auto label : lhsRel.relLabels) {
      lhsLabels.push_back(tableLabel(catalog->getTableCatalogEntry(transaction, label), relLabels));
    }
    for (const auto label : rhsRel.relLabels) {
      rhsLabels.push_back(tableLabel(catalog->getTableCatalogEntry(transaction, label), relLabels));
    }
    std::sort(lhsLabels.begin(), lhsLabels.end());
    std::sort(rhsLabels.begin(), rhsLabels.end());
    lhsLabels.erase(std::unique(lhsLabels.begin(), lhsLabels.end()),
                    lhsLabels.end());
    rhsLabels.erase(std::unique(rhsLabels.begin(), rhsLabels.end()),
                    rhsLabels.end());
    // A union-label anchor can use different physical relationship tables for
    // each anchor table. The combined PatternIR below still has to match the
    // query's complete relationship-label union. Relationships that do not
    // touch the anchor remain identical across grouped indexes.
    if (lhsLabels != rhsLabels &&
        !partitionPositions.contains(lhsRel.srcNodeIdx) &&
        !partitionPositions.contains(lhsRel.dstNodeIdx)) {
      return traceReject("non-anchor relationship labels differ");
    }
  }
  return true;
}

// Removing a source edge and recovering its endpoint by a stored key can
// disconnect the remaining topology. QueryGraph represents one connected
// component; predicates join separate components at collection level. Repair
// that invariant after all local rewrites, while retaining every expression
// object, node identity and cross-component equality predicate.
static void restoreConnectedQueryGraphs(NormalizedSingleQuery& query) {
  const auto components = [](const QueryGraphCollection& collection) {
    using Identities = std::set<std::string>;
    std::multiset<std::pair<Identities, Identities>> result;
    for (uint32_t i = 0; i < collection.getNumQueryGraphs(); ++i) {
      const auto* graph = collection.getQueryGraph(i);
      Identities nodes, relationships;
      for (const auto& node : graph->getQueryNodes()) {
        nodes.insert(node->getUniqueName());
      }
      for (const auto& relationship : graph->getQueryRels()) {
        relationships.insert(relationship->getUniqueName());
      }
      result.emplace(std::move(nodes), std::move(relationships));
    }
    return result;
  };
  for (uint32_t pi = 0; pi < query.getNumQueryParts(); ++pi) {
    auto* part = query.getQueryPartUnsafe(pi);
    for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
      auto* clause = part->getReadingClause(ci);
      if (clause->getClauseType() != ClauseType::MATCH) continue;
      auto* collection = clause->cast<BoundMatchClause>().getQueryGraphCollectionUnsafe();
      std::unordered_map<std::string, size_t> nodeOrder, relOrder;
      for (const auto& node : collection->getQueryNodes())
        nodeOrder.try_emplace(node->getUniqueName(), nodeOrder.size());
      for (const auto& rel : collection->getQueryRels())
        relOrder.try_emplace(rel->getUniqueName(), relOrder.size());
      QueryGraphCollection connected;
      for (const auto& node : collection->getQueryNodes()) {
        QueryGraph singleton;
        singleton.addQueryNode(node);
        connected.addAndMergeQueryGraphIfConnected(std::move(singleton));
      }
      for (const auto& rel : collection->getQueryRels()) {
        QueryGraph edge;
        addRelAndEndpoints(edge, rel);
        connected.addAndMergeQueryGraphIfConnected(std::move(edge));
      }
      if (connected.getNumQueryGraphs() == 0) continue;
      connected.finalize();
      // Repair connectivity only. Rebuilding an already valid component
      // changes node/edge order and can perturb unrelated OPTIONAL plans.
      if (components(*collection) == components(connected)) continue;
      // Connectivity repair must not reverse traversal ties in untouched
      // suffixes. addRelAndEndpoints inserts physical src before dst, whereas
      // MATCH (bound)<-[]-(fresh) deliberately starts with the bound node.
      // Preserve both original node and edge order inside each component.
      for (uint32_t gi = 0; gi < connected.getNumQueryGraphs(); ++gi) {
        auto* graph = connected.getQueryGraphUnsafe(gi);
        auto nodes = graph->getQueryNodes();
        auto rels = graph->getQueryRels();
        std::stable_sort(nodes.begin(), nodes.end(),
            [&](const auto& a, const auto& b) { return nodeOrder.at(a->getUniqueName()) < nodeOrder.at(b->getUniqueName()); });
        std::stable_sort(rels.begin(), rels.end(),
            [&](const auto& a, const auto& b) { return relOrder.at(a->getUniqueName()) < relOrder.at(b->getUniqueName()); });
        QueryGraph ordered;
        for (const auto& node : nodes) ordered.addQueryNode(node);
        for (const auto& rel : rels) ordered.addQueryRel(rel);
        *graph = std::move(ordered);
      }
      *collection = std::move(connected);
    }
  }
}

}  // namespace

bool RewriterV4::acceptRewriteChoice(const IndexRewriteCandidate& candidate,
                                     const PatternIR& current) {
  if (binder == nullptr || !binder->hasIndexRewriteReplay()) return true;
  // Include the actual binding identity: one FILL may cover either of two
  // disjoint, isomorphic regions, and those are different search branches.
  // Length prefixes make catalog and variable names unambiguous.
  std::string choice;
  const auto append = [&](const std::string& value) {
    choice += std::to_string(value.size()) + ":" + value;
  };
  append(candidate.entry->getName());
  for (const auto& node : candidate.indexIR.nodesInfo) {
    if (node.matchedIdx >= current.nodesInfo.size()) return false;
    append(current.nodesInfo[node.matchedIdx].uniqName);
  }
  choice += "/";
  for (const auto& rel : candidate.indexIR.relsInfo) {
    if (rel.matchedIdx >= current.relsInfo.size()) return false;
    append(current.relsInfo[rel.matchedIdx].uniqName);
  }
  return binder->acceptIndexRewriteChoice(choice);
}

namespace {
// A committed path embedding whose interior (private) images carry query
// edges outside the embedding keeps those vertices (retained private
// vertices, collectRetainedPatternVariables). Definition 2 (2) allows no such
// edge, so this goes beyond Algorithm 1; it is logged once per index
// (FILL_EMBED_RETAINED_PRIVATE; LSQB Q4 in Exp-3).
void noteRetainedPrivateVertices(const std::string& index, const PatternIR& query,
                                 const PatternIR& pattern) {
  const auto nodes = pattern.nodesInfo.size();
  if (nodes == 0 || pattern.relsInfo.size() + 1 != nodes) return;
  std::vector<size_t> degree(nodes, 0);
  for (const auto& rel : pattern.relsInfo) {
    if (rel.srcNodeIdx >= nodes || rel.dstNodeIdx >= nodes) return;
    ++degree[rel.srcNodeIdx];
    ++degree[rel.dstNodeIdx];
  }
  size_t extra = 0;
  for (size_t n = 0; n < nodes; ++n) {
    if (degree[n] > 2) return;
    const auto image = pattern.nodesInfo[n].matchedIdx;
    if (degree[n] != 2 || image >= query.nodesInfo.size()) continue;
    size_t queryDegree = 0;
    for (const auto& rel : query.relsInfo)
      queryDegree += (rel.srcNodeIdx == image) + (rel.dstNodeIdx == image);
    extra += queryDegree > 2 ? queryDegree - 2 : 0;
  }
  if (extra == 0) return;
  static std::mutex mutex;
  static std::set<std::string> noted;
  std::lock_guard<std::mutex> lock(mutex);
  if (noted.insert(index).second)
    LOG(INFO) << "FILL_EMBED_RETAINED_PRIVATE index=" << index << " extra_edges=" << extra;
}
}  // namespace

bool RewriterV4::rewriteMatchClause(BoundMatchClause& matchClause,
                                    NormalizedQueryPart& queryPart,
                                    PatternIR& nodesIR,
                                    IndexRewriteCandidate& candidate) {
  noteRetainedPrivateVertices(candidate.entry->getName(), nodesIR, candidate.indexIR);
  BoundRewriteTraceStep traceStep(*candidate.entry, candidate.indexIR, nodesIR);
  auto pre = collectPreRewriteInfo(matchClause, queryPart);

  if (candidate.info->fillType == FillEntryType::NODE &&
      !pre.projectedPatternUniques.empty()) {
    auto fillTable = getFillTableContext(*candidate.info);
    if (fillTable.has_value()) {
      for (size_t nodePos = 0; nodePos < nodesIR.nodesInfo.size(); ++nodePos) {
        const auto& node = nodesIR.nodesInfo[nodePos];
        if (!pre.projectedPatternUniques.contains(node.uniqName)) {
          continue;
        }
        for (const auto& column : candidate.info->indexColumnInfos) {
          if (column->columnType != IndexColumnType::NODE_PROPERTY) {
            continue;
          }
          auto target = getTargetForNodeProperty(
              nodePos, column->propertyName, nodesIR, *candidate.info,
              candidate.indexIR);
          if (!target.has_value()) {
            continue;
          }
          auto replacement = makeFillPropertyExpression(*fillTable, *target);
          deferredPropertyRewriteMap[deferredPropertyKey(
              node.uniqName, column->propertyName)] = replacement;
          deferredPropertyRewriteMap[deferredPropertyKey(
              node.varName, column->propertyName)] = replacement;
        }
      }
    }
  }

  rewritePatternGraph(queryPart, matchClause, nodesIR, candidate);
  if (candidate.info->getFillType() == FillEntryType::NODE &&
      !candidate.info->getPresenceColumns().empty()) {
    const auto fillTable = getFillTableContext(*candidate.info);
    const auto anchor = findAnchorInIndexIR(*candidate.info);
    const auto& node = nodesIR.nodesInfo[candidate.indexIR.nodesInfo[anchor].matchedIdx];
    for (const auto& column : candidate.info->getPresenceColumns()) {
      auto predicate = makeFillPropertyExpression(
          *fillTable, PropertyRewriteTarget{node.uniqName, node.varName, column});
      matchClause.setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(
          ExpressionType::AND, matchClause.getPredicate(), std::move(predicate)));
    }
  }
  // A scalar projection's default value is not evidence of a source row.
  // Legacy projection FILL catalogs store that witness as an internal row
  // count rather than a Boolean presence column (e.g. missing country vs '').
  std::optional<std::tuple<std::string, std::string, catalog::TableCatalogEntry*>>
      rowCountPresence;
  if (hasOnlyPublicNodeProjections(*candidate.info) &&
      matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
      !candidate.info->getRowCountColumn().empty()) {
    const auto fillTable = getFillTableContext(*candidate.info);
    const auto anchor = findAnchorInIndexIR(*candidate.info);
    const auto& node = nodesIR.nodesInfo[candidate.indexIR.nodesInfo[anchor].matchedIdx];
    auto present = binder->getExpressionBinder()->bindComparisonExpression(
        ExpressionType::GREATER_THAN,
        expression_vector{makeFillPropertyExpression(*fillTable,
            PropertyRewriteTarget{node.uniqName, node.varName, candidate.info->getRowCountColumn()}),
            binder->getExpressionBinder()->createLiteralExpression(Value(int64_t{0}))});
    if (additionalFillTables.empty()) {
      rowCountPresence = {present->getUniqueName(), node.uniqName, fillTable->entry};
    }
    matchClause.setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(
        ExpressionType::AND, matchClause.getPredicate(), std::move(present)));
  }
  rewritePropertyExpression(candidate.entry);
  prunePredicatesForRemovedPatterns(matchClause,
      computeRemovedPatternUniques(matchClause, pre.beforePatternUniques),
      candidate.info->getPredicateTemplates(), nodesIR, candidate.indexIR,
      binder == nullptr ? nullptr : binder->getExpressionBinder());
  applyIndexExpressionRewrites(candidate.entry, matchClause, queryPart);
  // Drop the row-count guard once the rewritten predicate proves it (see
  // literalImpliesProjectionRow). Inspect only top-level conjuncts of this
  // MATCH so OR branches and later clauses never discharge it.
  if (rowCountPresence.has_value() && matchClause.hasPredicate()) {
    const auto& [presenceName, anchorName, table] = *rowCountPresence;
    const auto conjuncts = matchClause.getPredicate()->splitOnAND();
    bool hasPresence = false, implied = false;
    for (const auto& conjunct : conjuncts) {
      if (conjunct->getUniqueName() == presenceName) hasPresence = true;
      else implied |= literalImpliesProjectionRow(*candidate.info, table, anchorName, *conjunct);
    }
    if (hasPresence && implied) {
      std::shared_ptr<Expression> kept;
      for (const auto& conjunct : conjuncts) {
        if (conjunct->getUniqueName() == presenceName) continue;
        kept = binder->getExpressionBinder()->combineBooleanExpressions(
            ExpressionType::AND, kept, conjunct);
      }
      matchClause.setPredicate(std::move(kept));
      VLOG(1) << "Projection literal implies FILL row presence; dropped " << presenceName;
    }
  }

  auto removed = computeRemovedPatternUniques(
      matchClause, pre.beforePatternUniques);
  // An OPTIONAL expansion may disappear completely while its FILL anchor
  // remains bound by an earlier query part. Keep that anchor in WITH output:
  // the rewritten aggregate and later query parts still read its properties.
  for (const auto& [expression, target] : propertyRewriteTargets) {
    removed.erase(target.newVarUniqueName);
  }
  for (uint32_t clauseIdx = 0;
       clauseIdx < queryPart.getNumReadingClause(); ++clauseIdx) {
    auto* clause = queryPart.getReadingClause(clauseIdx);
    if (clause == nullptr || clause == &matchClause ||
        clause->getClauseType() != ClauseType::MATCH) {
      continue;
    }
    auto* collection = clause->cast<BoundMatchClause>()
                           .getQueryGraphCollectionUnsafe();
    for (uint32_t graphIdx = 0;
         graphIdx < collection->getNumQueryGraphs(); ++graphIdx) {
      for (const auto& node : collection->getQueryGraph(graphIdx)
                                  ->getQueryNodes()) {
        removed.erase(node->getUniqueName());
      }
    }
  }
  if (!removed.empty()) {
    recordDeferredPredicatesFromMatch(matchClause, pre.uniqueToRawVar, removed,
                                      pre.projectedPatternUniques);
    prunePredicatesForRemovedPatterns(
        matchClause, removed, candidate.info->getPredicateTemplates(),
        nodesIR, candidate.indexIR,
        binder == nullptr ? nullptr : binder->getExpressionBinder());
    dropProjectionsForRemovedPatterns(queryPart, removed);
  }

  if (candidate.info->getFillType() == FillEntryType::REL) {
    if (const auto fill = getFillTableContext(*candidate.info)) {
      std::set<table_id_t> tables{fill->tableID};
      for (const auto& additional : additionalFillTables) tables.insert(additional.tableID);
      pruneGuaranteedDerivedEndpointPredicates(matchClause, *candidate.info, tables,
          *clientContext, *binder->getExpressionBinder());
    }
  }

  traceStep.commit();
  ++committedMatchRewrites;
  return true;
}

void RewriterV4::tryRewriteMatchClause(BoundMatchClause& matchClause,
                                        NormalizedQueryPart& queryPart) {
  RewriteStageTimer matchClauseTimer("v4.match_clause");
  auto catalog = clientContext->getCatalog();
  // A local nonrecursive MATCH can absorb at most one additional index edge
  // through a REL carrier. When every admitted index is longer than that,
  // the existing local-shape proof below will reject all of them; avoid the
  // catalog copy and graph conversion altogether.
  if (routeAdmission.active) {
    const auto* graphs = matchClause.getQueryGraphCollection();
    if (graphs->getNumQueryGraphs() == 1) {
      const auto* graph = graphs->getQueryGraph(0);
      if (std::all_of(routeAdmission.lengths.begin(), routeAdmission.lengths.end(),
              [&](size_t length) { return length > graph->getNumQueryRels() + 1; })) {
        bool recursive = false;
        for (size_t i = 0; i < graph->getNumQueryRels(); ++i)
          recursive |= graph->getQueryRel(i)->isRecursive();
        if (!recursive) return;
      }
    }
  }
  const auto* searchMode = neug::fill::env(neug::fill::Flag::IndexRewriteSearchMode);
  const bool heuristicRewrite = searchMode && std::string_view(searchMode) == "heuristic";
  const auto materializedColumns = [](const catalog::FillIndexAuxInfo& fill) {
    const auto& columns = fill.getTargetColumns();
    return std::count_if(columns.begin(), columns.end(), [](const auto& name) {
      return !name.starts_with("__neug_fill_state_");
    });
  };
  const auto preference = [&](IndexCatalogEntry* lhs, IndexCatalogEntry* rhs) {
    const auto* lhsFill = dynamic_cast<const catalog::FillIndexAuxInfo*>(&lhs->getAuxInfo());
    const auto* rhsFill = dynamic_cast<const catalog::FillIndexAuxInfo*>(&rhs->getAuxInfo());
    if (!lhsFill || !rhsFill) {
      if (lhsFill != rhsFill) return lhsFill != nullptr;
      return lhs->getName() < rhs->getName();
    }
    const auto& lhsPattern = lhsFill->getPatternIR();
    const auto& rhsPattern = rhsFill->getPatternIR();
    if (lhsPattern.relsInfo.size() != rhsPattern.relsInfo.size())
      return lhsPattern.relsInfo.size() > rhsPattern.relsInfo.size();
    if (heuristicRewrite) {
      const auto lhsColumns = materializedColumns(*lhsFill);
      const auto rhsColumns = materializedColumns(*rhsFill);
      if (lhsColumns != rhsColumns) return lhsColumns > rhsColumns;
    }
    const auto lhsNode = lhsFill->getFillType() == FillEntryType::NODE;
    const auto rhsNode = rhsFill->getFillType() == FillEntryType::NODE;
    if (lhsNode != rhsNode) return lhsNode;
    return lhs->getName() < rhs->getName();
  };
  if (!matchCatalogEntries_) {
    matchCatalogEntries_ = catalog->getExtendedIndexEntries(clientContext->getTransaction());
    // Staged and experiment-allowlist eligibility is fixed for this bound
    // query. Apply it once without the current route's length restriction.
    {
      SuspendedRouteAdmission allLengths;
      filterAllowedRewriteTargets(*matchCatalogEntries_);
    }
    // Candidate preference is independent of the MATCH clause and route
    // admission. Filtering preserves the relative order of this stable sort.
    std::stable_sort(matchCatalogEntries_->begin(), matchCatalogEntries_->end(), preference);
  }
  auto indexEntries = *matchCatalogEntries_;
  std::erase_if(indexEntries, [&](const auto* entry) {
    return !admitsIndex(*entry) || catalog->isExtendedIndexBuilding(entry->getName());
  });
  if (indexEntries.empty()) return;
  // The later local-shape gate cannot accept a nonrecursive connected MATCH
  // unless an index has enough local nodes and edges with compatible labels.
  // Filter such impossible entries before sorting and testing their proofs.
  const auto* earlyGraphs = matchClause.getQueryGraphCollection();
  if (routeAdmission.active && earlyGraphs->getNumQueryGraphs() == 1) {
    const auto* graph = earlyGraphs->getQueryGraph(0);
    const auto rels = graph->getQueryRels();
    const bool recursiveQuery = std::any_of(rels.begin(), rels.end(),
        [](const auto& rel) { return rel->isRecursive(); });
    if (!recursiveQuery) {
      const auto nodes = graph->getQueryNodes();
      const auto subset = [](const auto& wanted, const auto& available) {
        // An untyped query endpoint may acquire labels during later pruning.
        if (available.empty()) return true;
        return std::all_of(wanted.begin(), wanted.end(), [&](auto label) {
          return std::any_of(available.begin(), available.end(), [&](const auto* entry) {
            return entry->getTableID() == label;
          });
        });
      };
      std::erase_if(indexEntries, [&](const auto* entry) {
        const auto& info = entry->getAuxInfo().template cast<catalog::FillIndexAuxInfo>();
        const auto& index = info.getPatternIR();
        if (std::any_of(index.relsInfo.begin(), index.relsInfo.end(),
                [](const auto& rel) { return rel.relType != QueryRelType::NON_RECURSIVE; })) return false;
        const size_t missingAllowed = info.getFillType() == FillEntryType::REL ? 1 : 0;
        if (index.nodesInfo.size() > nodes.size() ||
            index.relsInfo.size() - std::min(index.relsInfo.size(), missingAllowed) > rels.size())
          return true;
        if (!std::all_of(index.nodesInfo.begin(), index.nodesInfo.end(), [&](const auto& node) {
              return std::any_of(nodes.begin(), nodes.end(),
                  [&](const auto& queryNode) { return subset(node.nodeLabels, queryNode->getEntries()); });
            })) return true;
        const auto missing = std::count_if(index.relsInfo.begin(), index.relsInfo.end(),
            [&](const auto& rel) {
              return std::none_of(rels.begin(), rels.end(),
                  [&](const auto& queryRel) {
                    const auto direction = queryRel->getDirectionType() == RelDirectionType::BOTH
                        ? EdgeType::UNDIRECTED : EdgeType::OUTGOING;
                    return queryRel->getRelType() == rel.relType &&
                        (direction == rel.edgeType ||
                         (direction == EdgeType::UNDIRECTED && rel.edgeType == EdgeType::OUTGOING)) &&
                        subset(rel.relLabels, queryRel->getEntries());
                  });
            });
        return missing > missingAllowed;
      });
      if (indexEntries.empty()) return;
    }
  }
  // The per-query cache already has this stable preference order.
  // Apply one verified substitution per pass and rebuild the match graph.
  const auto maxRewritePasses =
      mergedQueryIR_.relsInfo.size() + indexEntries.size() + 1;
  for (size_t pass = 0; pass < maxRewritePasses; ++pass) {
    auto queryGraphCollection = matchClause.getQueryGraphCollectionUnsafe();
    if (queryGraphCollection->getNumQueryGraphs() != 1) {
      if (currentQuery_ != nullptr) {
        mergedQueryIR_ = buildMergedQueryIR(*currentQuery_);
      }
      if (queryGraphCollection->getNumQueryGraphs() > 1 &&
          tryRewriteIndependentNodePresence(matchClause, queryPart, indexEntries)) {
        if (routeAdmission.active) return;
        continue;
      }
      return;
    }
    auto queryGraph = queryGraphCollection->getQueryGraphUnsafe(0);
    QueryGraphLabelAnalyzer labelAnalyzer(*clientContext,
                                          false /* throwOnViolate */);
    labelAnalyzer.pruneLabel(*queryGraph);
    // The merged gate IR must see this clause's pruned labels. Built before
    // pruning, an untyped union (e.g. HASTAG over FORUM/POST/COMMENT) never
    // equals the typed FILL source, so an OPTIONAL count whose anchor comes
    // from an earlier clause of the same part was never considered.
    if (currentQuery_ != nullptr &&
        (!longestOrder_ || !mergedRevision_ ||
         *mergedRevision_ != ::neug::binder::committedIndexRewrites)) {
      mergedQueryIR_ = buildMergedQueryIR(*currentQuery_);
      mergedRevision_ = ::neug::binder::committedIndexRewrites;
    }
    auto nodesIR = convertGraphPatternToIR(*queryGraph);
    // A scalar summary can hide a small, filtered endpoint and force a scan
    // of its larger carrier. Keep that endpoint available through a row FILL
    // when it collapses the same amount of traversal. This only orders trials:
    // all source, multiplicity and retained-expression checks still apply.
    std::unordered_set<const IndexCatalogEntry*> filteredEndpointRows;
    const auto conjunctivePredicates =
        matchClause.getMatchClauseType() == MatchClauseType::MATCH
            ? matchClause.getConjunctivePredicates() : expression_vector{};
    const bool hasEndpointEquality = std::any_of(
        conjunctivePredicates.begin(), conjunctivePredicates.end(),
        [](const auto& predicate) {
          if (predicate->expressionType != ExpressionType::EQUALS ||
              predicate->getNumChildren() != 2) return false;
          for (idx_t side = 0; side < 2; ++side) {
            const auto& key = predicate->getChild(side);
            const auto& value = predicate->getChild(1 - side);
            if (key->expressionType == ExpressionType::PROPERTY &&
                (value->expressionType == ExpressionType::LITERAL ||
                 value->expressionType == ExpressionType::PARAMETER)) return true;
          }
          return false;
        });
    if (matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
        hasEndpointEquality) {
      for (const auto* entry : indexEntries) {
        const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
        if (info.getPatternIR().relsInfo.size() < 2 ||
            !provesProjectionRowSourceCached(info)) continue;
        auto indexed = info.getPatternIR();
        auto requested = nodesIR;
        const auto [matched, ignored] = PatternIR::findMatch(
            requested, indexed, entry->getName(), [&]() {
              if (!sourceDirectionsCoverMatchedRows(indexed, requested, clientContext) ||
                  !projectionRowPredicatesCovered(info, indexed, requested, matchClause)) return false;
              std::vector<uint64_t> cardinalities;
              std::vector<bool> filtered;
              for (const auto& name : {info.getSrcNodeUniqueName(), info.getDstNodeUniqueName()}) {
                const auto pos = indexed.nodeUniqNameToPos.find(name);
                if (pos == indexed.nodeUniqNameToPos.end()) return false;
                const auto mapped = indexed.nodesInfo[pos->second].matchedIdx;
                if (mapped >= requested.nodesInfo.size()) return false;
                const auto& node = requested.nodesInfo[mapped];
                if (node.nodeLabels.size() != 1) return false;
                auto* table = clientContext->getStatsManager()->getTable(*node.nodeLabels.begin());
                if (table == nullptr) return false;
                auto cardinality = table->cast<storage::NodeTable>()
                    .getStats(clientContext->getTransaction()).getTableCard();
                bool hasEquality = false;
                for (const auto& predicate : conjunctivePredicates) {
                  if (predicate->expressionType != ExpressionType::EQUALS ||
                      predicate->getNumChildren() != 2) continue;
                  for (idx_t side = 0; side < 2; ++side) {
                    const auto key = predicate->getChild(side);
                    const auto value = predicate->getChild(1 - side);
                    if (key->expressionType != ExpressionType::PROPERTY ||
                        (value->expressionType != ExpressionType::LITERAL &&
                         value->expressionType != ExpressionType::PARAMETER)) continue;
                    const auto& property = key->constCast<PropertyExpression>();
                    if (property.getVariableName() != node.uniqName) continue;
                    hasEquality = true;
                    if (property.isPrimaryKey()) cardinality = 1;
                  }
                }
                cardinalities.push_back(cardinality);
                filtered.push_back(hasEquality);
              }
              const auto endpoint = filtered[0] && !filtered[1] && cardinalities[0] < cardinalities[1]
                  ? 0 : filtered[1] && !filtered[0] && cardinalities[1] < cardinalities[0] ? 1 : -1;
              if (endpoint < 0) return false;
              // Another branch can already supply a cheaper starting point
              // (e.g. a small tag class). In that case an in-place scalar
              // filter avoids an extra endpoint expansion after the join.
              for (const auto& predicate : conjunctivePredicates) {
                if (predicate->expressionType != ExpressionType::EQUALS ||
                    predicate->getNumChildren() != 2) continue;
                for (idx_t side = 0; side < 2; ++side) {
                  const auto key = predicate->getChild(side);
                  const auto value = predicate->getChild(1 - side);
                  if (key->expressionType != ExpressionType::PROPERTY ||
                      (value->expressionType != ExpressionType::LITERAL &&
                       value->expressionType != ExpressionType::PARAMETER)) continue;
                  const auto& property = key->constCast<PropertyExpression>();
                  const auto pos = requested.nodeUniqNameToPos.find(property.getVariableName());
                  if (pos == requested.nodeUniqNameToPos.end()) continue;
                  const auto& node = requested.nodesInfo[pos->second];
                  if (node.nodeLabels.size() != 1) continue;
                  auto* table = clientContext->getStatsManager()->getTable(*node.nodeLabels.begin());
                  if (table == nullptr) continue;
                  const auto rows = property.isPrimaryKey() ? uint64_t{1} :
                      table->cast<storage::NodeTable>().getStats(clientContext->getTransaction()).getTableCard();
                  if (rows < cardinalities[endpoint]) return false;
                }
              }
              return true;
            });
        (void)ignored;
        if (matched) filteredEndpointRows.insert(entry);
      }
    }
    // The initial ordering already has the required larger-pattern priority.
    // Only allocate and reorder slots when a row index can move ahead.
    if (!filteredEndpointRows.empty()) {
      std::unordered_map<size_t, std::vector<size_t>> equalSizeSlots;
      for (size_t slot = 0; slot < indexEntries.size(); ++slot) {
        equalSizeSlots[indexEntries[slot]->getAuxInfo().cast<FillIndexAuxInfo>()
                             .getPatternIR().relsInfo.size()].push_back(slot);
      }
      for (const auto& [size, slots] : equalSizeSlots) {
        (void)size;
        std::vector<IndexCatalogEntry*> ranked;
        for (auto slot : slots) ranked.push_back(indexEntries[slot]);
        std::stable_partition(ranked.begin(), ranked.end(),
            [&](const auto* entry) { return filteredEndpointRows.contains(entry); });
        for (size_t i = 0; i < slots.size(); ++i) indexEntries[slots[i]] = ranked[i];
      }
    }

    for (auto& rel : queryGraph->queryRels) {
      if (std::find(relExpressions.begin(), relExpressions.end(), rel) ==
          relExpressions.end()) {
        relExpressions.push_back(rel);
      }
    }

    // A union-label node is scanned from several physical node tables. Group
    // otherwise identical aggregate FILL indexes so their table-specific
    // properties can cover the logical union node in one rewrite.
    const bool hasUnionNode = std::any_of(
        nodesIR.nodesInfo.begin(), nodesIR.nodesInfo.end(),
        [](const auto& node) { return node.nodeLabels.size() > 1; });
    // A union-label anchor introduced by this OPTIONAL is not a previously
    // bound row key. A per-label aggregate cannot be substituted for its
    // whole optional suffix merely because the local pattern matches.
    bool optionalIntroducesUnionNode = false;
    if (hasUnionNode && matchClause.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH) {
      for (const auto& node : nodesIR.nodesInfo) {
        if (node.nodeLabels.size() <= 1) continue;
        bool previouslyBound = false;
        if (currentQuery_ != nullptr) {
          bool reachedBoundary = false;
          for (uint32_t pi = 0; pi < currentQuery_->getNumQueryParts() && !reachedBoundary; ++pi) {
            const auto* part = currentQuery_->getQueryPart(pi);
            for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
              const auto* prior = part->getReadingClause(ci);
              if (prior == &matchClause) { reachedBoundary = true; break; }
              if (prior->getClauseType() != ClauseType::MATCH) continue;
              for (const auto& seen : prior->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryNodes()) {
                if (seen->getUniqueName() == node.uniqName) previouslyBound = true;
              }
            }
          }
        }
        optionalIntroducesUnionNode |= !previouslyBound;
      }
    }
    if (hasUnionNode) {
    for (auto* rawPrimary : indexEntries) {
      auto* primaryEntry = rawPrimary->ptrCast<IndexCatalogEntry>();
      auto& primaryInfo = primaryEntry->getAuxInfoUnsafe()
                              .cast<catalog::FillIndexAuxInfo>();
      // A property-free endpoint set replaces only the matched subgraph
      // inside the OPTIONAL. Its coverage proof requires a bound anchor and
      // COUNT(DISTINCT fresh_endpoint), preserving null extension.
      if (optionalIntroducesUnionNode && !(hasEndpointSetContract(primaryInfo) &&
          hasRecursiveEndpointContract(primaryInfo) &&
          primaryInfo.getTargetColumns().empty())) continue;
      if ((primaryInfo.getFillType() != FillEntryType::NODE &&
           primaryInfo.getFillType() != FillEntryType::REL) ||
          (primaryInfo.getTargetColumns().empty() &&
           !hasOrderedDerivedRelEndpoints(primaryInfo, clientContext))) {
        continue;
      }
      const auto primaryAnchor = findAnchorInIndexIR(primaryInfo);
      const auto& primaryPattern = primaryInfo.getPatternIR();
      if (primaryPattern.nodesInfo.size() > nodesIR.nodesInfo.size() ||
          primaryPattern.relsInfo.size() > nodesIR.relsInfo.size()) {
        continue;
      }
      if (primaryAnchor >= primaryPattern.nodesInfo.size() ||
          primaryPattern.nodesInfo[primaryAnchor].nodeLabels.size() != 1) {
        continue;
      }
      const bool derivedFamily =
          hasOrderedDerivedRelEndpoints(primaryInfo, clientContext);
      std::set<size_t> partitionPositions{primaryAnchor};
      if (derivedFamily) {
        partitionPositions.insert(primaryPattern.nodeUniqNameToPos.at(
            primaryInfo.getDstNodeUniqueName()));
      }
      bool labelsPossible = true;
      for (size_t i = 0; i < primaryPattern.nodesInfo.size(); ++i) {
        if (partitionPositions.contains(i)) continue;
        if (std::none_of(nodesIR.nodesInfo.begin(), nodesIR.nodesInfo.end(),
                         [&](const auto& node) {
                           return PatternIR::labelsEqual(
                               node.nodeLabels, primaryPattern.nodesInfo[i].nodeLabels);
                         })) {
          labelsPossible = false;
          break;
        }
      }
      if (!labelsPossible) continue;

      auto [cachedGroup, inserted] = aggregateGroups.try_emplace(primaryEntry);
      if (inserted) {
        cachedGroup->second = [&]() -> std::optional<AggregateIndexGroup> {
      const auto primaryFill = getFillTableContext(primaryInfo);
      if (!primaryFill.has_value()) return std::nullopt;
      std::vector<FillTableContext> fillTables;
      std::vector<const PatternIR*> groupedPatterns;
      bool allAggregateEndpointSetSources = true;
      std::set<std::vector<table_id_t>> coveredPartitions;
      std::map<size_t, std::set<table_id_t>> partitionLabels;
      for (auto* rawGrouped : indexEntries) {
        auto* groupedEntry = rawGrouped->ptrCast<IndexCatalogEntry>();
        auto& groupedInfo = groupedEntry->getAuxInfoUnsafe()
                                .cast<catalog::FillIndexAuxInfo>();
        if (!sameNodeAggregateIndexExceptAnchorLabel(
                primaryInfo, groupedInfo, catalog,
                clientContext->getTransaction(), relLabels, clientContext)) {
          continue;
        }
        std::vector<table_id_t> partition;
        for (const auto pos : partitionPositions) {
          const auto& labels = groupedInfo.getPatternIR().nodesInfo[pos].nodeLabels;
          if (labels.size() != 1) break;
          partition.push_back(labels.front());
        }
        if (partition.size() != partitionPositions.size() ||
            coveredPartitions.contains(partition)) continue;
        auto fillTable = getFillTableContext(groupedInfo);
        if (!fillTable.has_value()) {
          continue;
        }
        const auto hasAllColumns = std::all_of(
            primaryInfo.getTargetColumns().begin(),
            primaryInfo.getTargetColumns().end(), [&](const auto& column) {
              return column.starts_with(
                     InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) ||
                     (primaryFill->entry->containsProperty(column) &&
                      fillTable->entry->containsProperty(column) &&
                      primaryFill->entry->getProperty(column).getType() ==
                          fillTable->entry->getProperty(column).getType());
            });
        if (!hasAllColumns) {
          continue;
        }
        coveredPartitions.insert(partition);
        size_t labelPos = 0;
        for (const auto pos : partitionPositions)
          partitionLabels[pos].insert(partition[labelPos++]);
        fillTables.push_back(*fillTable);
        groupedPatterns.push_back(&groupedInfo.getPatternIR());
        allAggregateEndpointSetSources &=
            provesAggregateEndpointSetSourceCached(groupedInfo) ||
            provesNodePresenceSetSourceCached(groupedInfo);
      }
      if (fillTables.size() < 2) {
        VLOG(1) << "Multi-label aggregate candidate "
                << primaryEntry->getName()
                << " covers fewer than two physical labels";
        return std::nullopt;
      }

      // A union of endpoint labels denotes every compatible endpoint pair.
      // Missing one materialized partition would silently narrow that domain.
      // Require the complete product; exact PatternIR matching below also
      // checks every source relationship-label union against the query.
      size_t expectedPartitions = 1;
      for (const auto& [pos, labels] : partitionLabels) {
        (void)pos;
        expectedPartitions *= labels.size();
      }
      if (coveredPartitions.size() != expectedPartitions) return std::nullopt;

      auto combinedIndexIR = primaryPattern;
      for (const auto& [pos, labels] : partitionLabels) {
        combinedIndexIR.nodesInfo[pos].nodeLabels.assign(labels.begin(), labels.end());
      }
      const auto appendUniqueLabels = [](auto& target, const auto& source) {
        for (const auto label : source) {
          if (std::find(target.begin(), target.end(), label) == target.end()) {
            target.push_back(label);
          }
        }
      };
      for (const auto* pattern : groupedPatterns) {
        for (size_t i = 0; i < combinedIndexIR.relsInfo.size(); ++i) {
          appendUniqueLabels(combinedIndexIR.relsInfo[i].relLabels,
                             pattern->relsInfo[i].relLabels);
        }
      }
      if (derivedFamily) {
        // Each branch must equal the combined source restricted to its typed
        // endpoint pair. Merely unioning R1 from one branch with R2 from
        // another is insufficient when both edge types fit both partitions.
        for (const auto* pattern : groupedPatterns) {
          for (size_t i = 0; i < combinedIndexIR.relsInfo.size(); ++i) {
            const auto& rel = pattern->relsInfo[i];
            if (rel.relType != QueryRelType::NON_RECURSIVE) {
              // Recursive labels describe the whole traversal domain, not a
              // single physical step between the projected endpoint labels.
              // Every branch has already proved the same rebound path
              // contract; never prune away a zero-hop endpoint partition.
              if (!hasRecursiveEndpointContract(primaryInfo) ||
                  !PatternIR::labelsEqual(rel.relLabels,
                      combinedIndexIR.relsInfo[i].relLabels)) return std::nullopt;
              continue;
            }
            const auto& srcLabels = pattern->nodesInfo[rel.srcNodeIdx].nodeLabels;
            const auto& dstLabels = pattern->nodesInfo[rel.dstNodeIdx].nodeLabels;
            const auto contains = [](const auto& labels, auto id) {
              return std::find(labels.begin(), labels.end(), id) != labels.end();
            };
            std::vector<common::oid_t> expectedLabels;
            for (const auto label : combinedIndexIR.relsInfo[i].relLabels) {
              const auto* table = catalog->getTableCatalogEntry(
                  clientContext->getTransaction(), label);
              if (table == nullptr || table->getType() != CatalogEntryType::REL_TABLE_ENTRY)
                return std::nullopt;
              const auto& edge = table->constCast<RelTableCatalogEntry>();
              const bool forward = contains(srcLabels, edge.getSrcTableID()) &&
                  contains(dstLabels, edge.getDstTableID());
              const bool reverse = rel.edgeType == EdgeType::UNDIRECTED &&
                  contains(dstLabels, edge.getSrcTableID()) &&
                  contains(srcLabels, edge.getDstTableID());
              if (forward || reverse) expectedLabels.push_back(label);
            }
            if (!PatternIR::labelsEqual(expectedLabels, rel.relLabels))
              return std::nullopt;
          }
        }
      }
      for (auto& node : combinedIndexIR.nodesInfo) {
        node.undirected.clear();
        node.outgoing.clear();
        node.incoming.clear();
      }
      for (const auto& rel : combinedIndexIR.relsInfo) {
        if (rel.edgeType == EdgeType::UNDIRECTED) {
          combinedIndexIR.nodesInfo[rel.srcNodeIdx].undirected.emplace_back(
              rel.dstNodeIdx, rel.relLabels);
          combinedIndexIR.nodesInfo[rel.dstNodeIdx].undirected.emplace_back(
              rel.srcNodeIdx, rel.relLabels);
        } else {
          combinedIndexIR.nodesInfo[rel.srcNodeIdx].outgoing.emplace_back(
              rel.dstNodeIdx, rel.relLabels);
          combinedIndexIR.nodesInfo[rel.dstNodeIdx].incoming.emplace_back(
              rel.srcNodeIdx, rel.relLabels);
        }
      }

          return AggregateIndexGroup{std::move(combinedIndexIR), std::move(fillTables),
                                     allAggregateEndpointSetSources};
        }();
      }
      if (!cachedGroup->second.has_value()) continue;
      const auto& combinedIndexIR = cachedGroup->second->pattern;
      const auto& fillTables = cachedGroup->second->fillTables;
      auto mergedIndexIR = combinedIndexIR;
      auto [gateMatch, _] = PatternIR::findMatch(
          mergedQueryIR_, mergedIndexIR, primaryEntry->getName());
      if (!gateMatch) {
        VLOG(1) << "Multi-label aggregate candidate "
                << primaryEntry->getName()
                << " failed merged-query PatternIR match";
        continue;
      }
      auto localIndexIR = combinedIndexIR;
      auto [localMatch, localStart] =
          PatternIR::findMatch(nodesIR, localIndexIR, primaryEntry->getName());
      (void)localStart;
      if (!localMatch) {
        VLOG(1) << "Multi-label aggregate candidate "
                << primaryEntry->getName()
                << " failed local PatternIR match";
        continue;
      }

      expressionsToRewrite.clear();
      propertyRewriteTargets.clear();
      IndexRewriteCandidate candidate{primaryEntry, &primaryInfo,
                                      std::move(localIndexIR), queryGraph};
      if (!validateRewriteCandidate(matchClause, queryPart, nodesIR,
                                    candidate)) {
        if (tryAddRecursiveEndpointGuard(matchClause, queryPart, nodesIR, candidate, &fillTables)) return;
        auto alternateIR = combinedIndexIR;
        auto [accepted, ignoredStart] = PatternIR::findMatch(
            nodesIR, alternateIR, primaryEntry->getName(), [&]() {
              expressionsToRewrite.clear();
              propertyRewriteTargets.clear();
              candidate.indexIR = alternateIR;
              return validateRewriteCandidate(matchClause, queryPart, nodesIR,
                                               candidate);
            });
        (void)ignoredStart;
        if (!accepted) continue;
      }
      const auto rewritesAggregate = std::any_of(
          propertyRewriteTargets.begin(), propertyRewriteTargets.end(),
          [](const auto& target) {
            return target.first != nullptr &&
                   target.first->expressionType ==
                       ExpressionType::AGGREGATE_FUNCTION;
          });
      const bool endpointProjectionFamily = derivedFamily &&
          primaryInfo.getTargetColumns().empty();
      // Matching templates and labels alone do not prove identical grouping
      // domains. Every branch must independently establish its endpoint set.
      if (aggregateEndpointPresenceOnlyCandidate &&
          !cachedGroup->second->allAggregateEndpointSetSources) continue;
      if (!rewritesAggregate && !endpointProjectionFamily &&
          !aggregateEndpointPresenceOnlyCandidate) {
        VLOG(1) << "Multi-label aggregate candidate "
                << primaryEntry->getName()
                << " did not register an aggregate rewrite target";
        continue;
      }

      additionalFillTables.clear();
      auto primaryFill = getFillTableContext(primaryInfo);
      for (const auto& fillTable : fillTables) {
        if (!primaryFill.has_value() ||
            fillTable.tableID != primaryFill->tableID) {
          additionalFillTables.push_back(fillTable);
        }
      }
      if (!acceptRewriteChoice(candidate, nodesIR)) continue;
      if (!rewriteMatchClause(matchClause, queryPart, nodesIR, candidate)) {
        THROW_INDEX_EXCEPTION("fail to rewrite multi-label node aggregate");
      }
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied multi-label index rewrite with "
                << fillTables.size() << " physical indexes for: "
                << primaryEntry->getName();
      additionalFillTables.clear();
      return;
    }
    }

    bool appliedInPass = false;
    for (auto entry : indexEntries) {
      additionalFillTables.clear();
      auto indexEntry = entry->ptrCast<IndexCatalogEntry>();
      auto& indexInfo =
          indexEntry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
      // DISTINCT FILLs may only be consumed by the whole-fragment path below.
      if (hasDistinctFillShape(indexInfo)) continue;
      auto& fullIndexIR = indexInfo.getPatternIR();
      if (mergedQueryIR_.nodesInfo.empty() ||
          fullIndexIR.nodesInfo.size() > mergedQueryIR_.nodesInfo.size()) {
        continue;
      }
      // A split REL anchor removes one edge, never a node. Weighted recursive
      // property coverage is the only path that needs no complete local match.
      const auto minLocalRels = fullIndexIR.relsInfo.size() -
          (indexInfo.getFillType() == FillEntryType::REL &&
           !fullIndexIR.relsInfo.empty() ? 1 : 0);
      const auto missingRels = std::count_if(
          fullIndexIR.relsInfo.begin(), fullIndexIR.relsInfo.end(),
          [&](const auto& indexRel) {
            return std::none_of(nodesIR.relsInfo.begin(), nodesIR.relsInfo.end(),
                                [&](const auto& rel) {
                                  return rel.relType == indexRel.relType &&
                                      (rel.edgeType == indexRel.edgeType ||
                                       (rel.edgeType == EdgeType::UNDIRECTED &&
                                        indexRel.edgeType == EdgeType::OUTGOING)) &&
                                      PatternIR::labelsEqual(rel.relLabels, indexRel.relLabels);
                                });
          });
      const bool localShapePossible =
          missingRels <= (indexInfo.getFillType() == FillEntryType::REL ? 1 : 0) &&
          fullIndexIR.nodesInfo.size() <= nodesIR.nodesInfo.size() &&
          minLocalRels <= nodesIR.relsInfo.size() &&
          std::all_of(fullIndexIR.nodesInfo.begin(), fullIndexIR.nodesInfo.end(),
                      [&](const auto& indexNode) {
                        return std::any_of(
                            nodesIR.nodesInfo.begin(), nodesIR.nodesInfo.end(),
                            [&](const auto& node) {
                              return PatternIR::labelsEqual(
                                  node.nodeLabels, indexNode.nodeLabels);
                            });
                      });
      if (!localShapePossible && !matchesWeightedRecursiveRelPropertyIndex(
              IndexRewriteCandidate{indexEntry, &indexInfo, {}, queryGraph})) {
        continue;
      }
      auto indexInfoCopied = nodesIR;
      expressionsToRewrite.clear();
      propertyRewriteTargets.clear();
      auto candidate =
          makeRewriteCandidate(matchClause, indexInfoCopied, indexEntry, fullIndexIR);
      if (!candidate.has_value()) {
        VLOG(1) << "FILL local structural match declined: " << indexEntry->getName();
        continue;
      }
      // Structural REL rewrites consume only the verified local match. Other
      // FILL kinds retain their global gate; recursive coverage retains its IR.
      if (indexInfo.getFillType() != FillEntryType::REL ||
          candidate->weightedRecursiveRelCoverageOnly) {
        auto indexCopy = fullIndexIR;
        auto [gateMatch, _] = PatternIR::findMatch(
            mergedQueryIR_, indexCopy, indexEntry->getName());
        if (!gateMatch && indexInfo.getFillType() != FillEntryType::REL) {
          // A query can contain repeated parameterized aggregate regions.
          // The merged graph's first mapping need not be the local consumer.
          // Accept a complete local source match only for node aggregates;
          // validateRewriteCandidate still proves the complete grouping,
          // predicates, multiplicity and escaping-expression contract below.
          const bool localAggregateMatch =
              indexInfo.getFillType() == FillEntryType::NODE &&
              (provesCompleteNodeAggregateGroup(
                   indexInfo, candidate->indexIR, indexInfoCopied,
                   matchClause, queryPart, *clientContext, currentQuery_) ||
               provesCompleteNodeAggregateGroup(
                   indexInfo, candidate->indexIR, indexInfoCopied,
                   matchClause, queryPart, *clientContext, currentQuery_,
                   true /* joinedRows */));
          if (!localAggregateMatch) {
            VLOG(1) << "FILL merged structural match declined: " << indexEntry->getName();
            continue;
          }
        }
        if (candidate->weightedRecursiveRelCoverageOnly) {
          candidate->indexIR = std::move(indexCopy);
        }
      }
      const auto acceptsCandidate = [&]() {
        return validateRewriteCandidate(matchClause, queryPart, indexInfoCopied,
                                         *candidate) &&
            acceptRewriteChoice(*candidate, indexInfoCopied);
      };
      if (!acceptsCandidate()) {
        if (tryAddRecursiveEndpointGuard(matchClause, queryPart, indexInfoCopied, *candidate)) return;
        // Symmetric patterns can map retained keys to the wrong endpoints.
        // Search other complete mappings under the same semantic guard.
        if ((indexInfo.getFillType() != FillEntryType::NODE &&
             indexInfo.getFillType() != FillEntryType::REL) ||
            candidate->splitRelAnchor ||
            candidate->weightedRecursiveRelCoverageOnly) continue;
        auto alternateIR = fullIndexIR;
        auto [accepted, ignoredStart] = PatternIR::findMatch(
            indexInfoCopied, alternateIR, indexEntry->getName(), [&]() {
              expressionsToRewrite.clear();
              propertyRewriteTargets.clear();
              candidate->indexIR = alternateIR;
              return acceptsCandidate();
            });
        (void)ignoredStart;
        if (!accepted) continue;
      }
      const auto rewritesAggregate = std::any_of(
          propertyRewriteTargets.begin(), propertyRewriteTargets.end(),
          [](const auto& target) {
            return target.first != nullptr &&
                   target.first->expressionType ==
                       ExpressionType::AGGREGATE_FUNCTION;
          });
      // A public count replacement produces a complete executable aggregate.
      // This closed rule family can continue into another remaining region;
      // the next pass rediscovers its proof from that expression and catalog.
      // Other aggregate transformations retain their original stop boundary.
      bool continueCountComposition = rewritesAggregate &&
          (indexInfo.getFillType() == FillEntryType::NODE || indexInfo.getFillType() == FillEntryType::REL) &&
          !indexInfo.usesWorkloadCompatibility() &&
          (indexInfo.getFillType() == FillEntryType::NODE || hasOrderedDerivedRelEndpoints(indexInfo, clientContext)) &&
          matchClause.getMatchClauseType() == MatchClauseType::MATCH &&
          !candidate->indexIR.relsInfo.empty() && queryPart.hasProjectionBody();
      if (continueCountComposition) {
        const auto countTable = getFillTableContext(indexInfo);
        for (const auto& aggregate : queryPart.getProjectionBody()->getAggregateExpressions()) {
          const auto target = propertyRewriteTargets.find(aggregate.get());
          if (aggregate == nullptr || aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
              target == propertyRewriteTargets.end()) {
            continueCountComposition = false;
            break;
          }
          const auto* function = aggregate->constPtrCast<AggregateFunctionExpression>();
          const auto& functionName = function->getFunction().name;
          const bool stringExtremum = target->second.countAggregateOperand &&
              (functionName == "MIN" || functionName == "MAX") &&
              aggregate->getDataType().getLogicalTypeID() == LogicalTypeID::STRING;
          if (aggregate->getDataType().getLogicalTypeID() != LogicalTypeID::INT64 && !stringExtremum) {
            continueCountComposition = false;
            break;
          }
          bool publicCount = false;
          for (size_t column = 0; column < indexInfo.getTargetColumns().size(); ++column)
            publicCount |= isPublicRowCount(indexInfo, column) &&
                indexInfo.getTargetColumns()[column] == target->second.newPropertyName &&
                countTable.has_value() && countTable->entry->containsProperty(target->second.newPropertyName) &&
                countTable->entry->getProperty(target->second.newPropertyName).getType().getLogicalTypeID() ==
                    LogicalTypeID::INT64;
          const bool countIdentity = function->getFunction().name == "COUNT" &&
              function->getNumChildren() == 1 && function->getChild(0) != nullptr &&
              function->getChild(0)->expressionType == ExpressionType::PATTERN;
          if (!publicCount || (function->isDistinct() && !target->second.countAggregateOperand) ||
              target->second.directionAwareSameLabelRel ||
              (!target->second.countAggregateOperand && function->getFunction().name != "COUNT_STAR" &&
               !countIdentity)) {
            continueCountComposition = false;
            break;
          }
        }
      }
      std::vector<std::string> consumedRelationships;
      if (continueCountComposition) {
        for (const auto& relationship : candidate->indexIR.relsInfo) {
          if (relationship.matchedIdx >= indexInfoCopied.relsInfo.size()) {
            continueCountComposition = false;
            break;
          }
          consumedRelationships.push_back(indexInfoCopied.relsInfo[relationship.matchedIdx].uniqName);
        }
      }
      if (!rewriteMatchClause(matchClause, queryPart, indexInfoCopied,
                              *candidate)) {
        THROW_INDEX_EXCEPTION("fail to rewrite");
      }
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied index rewrite with index: "
                << indexEntry->getName();
      // Longest order: the round loop continues after any rewrite, including
      // an aggregate one (Algorithm 1 keeps rewriting the stage).
      if (routeAdmission.active) return;
      if (rewritesAggregate && !continueCountComposition) {
        return;
      }
      if (continueCountComposition) {
        const auto* remaining = matchClause.getQueryGraphCollection();
        bool sourceRelationshipSurvived = false;
        for (uint32_t graph = 0; graph < remaining->getNumQueryGraphs(); ++graph)
          for (const auto& name : consumedRelationships)
            sourceRelationshipSurvived |= remaining->getQueryGraph(graph)->containsQueryRel(name);
        // A derived relationship can replace a single source relationship:
        // graph size need not shrink, but every matched source binding must
        // have been consumed. The next pass matches only the remaining graph.
        if (pendingPreQueryPart.has_value() || sourceRelationshipSurvived || consumedRelationships.empty()) return;
      }
      if (candidate->weightedRecursiveRelCoverageOnly) {
        return;
      }
      if (routeAdmission.active) return;
      appliedInPass = true;
      break;
    }
    if (!appliedInPass) {
      return;
    }
  }
}

bool RewriterV4::tryRewriteQueryPart(NormalizedQueryPart& queryPart) {
  RewriteStageTimer queryPartTimer("v4.query_part");
  if (queryPart.hasUpdatingClause()) {
    return false;
  }

  bool removedReadingClause = false;
  for (auto i = 0u; i < queryPart.getNumReadingClause();) {
    auto* clause = queryPart.getReadingClause(i);
    if (clause->getClauseType() == ClauseType::MATCH) {
      auto& match = clause->cast<BoundMatchClause>();
      const auto committedBefore = ::neug::binder::committedIndexRewrites;
      tryRewriteMatchClause(match, queryPart);
      const bool stopAfterClause = routeAdmission.active &&
          ::neug::binder::committedIndexRewrites != committedBefore;
      auto* graphCollection = match.getQueryGraphCollectionUnsafe();
      bool hasRemainingPattern = false;
      for (uint32_t graphIdx = 0;
           graphIdx < graphCollection->getNumQueryGraphs(); ++graphIdx) {
        const auto* graph = graphCollection->getQueryGraph(graphIdx);
        if (graph->getNumQueryNodes() != 0 || graph->getNumQueryRels() != 0) {
          hasRemainingPattern = true;
          break;
        }
      }
      if (!hasRemainingPattern) {
        queryPart.removeReadingClause(i);
        removedReadingClause = true;
        if (stopAfterClause) break;
        continue;
      }
      if (stopAfterClause) break;
    }
    if (i < queryPart.getNumReadingClause() &&
        queryPart.getReadingClause(i) == clause) {
      ++i;
    }
  }
  return removedReadingClause && queryPart.getNumReadingClause() == 0;
}

static bool containsAggregateExpression(
    const std::shared_ptr<Expression>& expression) {
  if (expression == nullptr) {
    return false;
  }
  if (expression->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    return true;
  }
  if (expression->expressionType == ExpressionType::CASE_ELSE) {
    auto* caseExpr = expression->ptrCast<CaseExpression>();
    if (caseExpr != nullptr) {
      for (auto i = 0u; i < caseExpr->getNumCaseAlternatives(); ++i) {
        const auto* alternative = caseExpr->getCaseAlternative(i);
        if (alternative != nullptr &&
            (containsAggregateExpression(alternative->whenExpression) ||
             containsAggregateExpression(alternative->thenExpression))) {
          return true;
        }
      }
      return containsAggregateExpression(caseExpr->getElseExpression());
    }
  }
  for (auto i = 0u; i < expression->getNumChildren(); ++i) {
    if (containsAggregateExpression(expression->getChild(i))) {
      return true;
    }
  }
  return false;
}

static bool sameProjectedOutput(const std::shared_ptr<Expression>& lhs,
                                const std::shared_ptr<Expression>& rhs) {
  if (lhs == nullptr || rhs == nullptr) {
    return lhs == rhs;
  }
  if (lhs->getUniqueName() == rhs->getUniqueName()) {
    return true;
  }
  if (lhs->hasAlias() && rhs->hasAlias() &&
      lhs->getAlias() == rhs->getAlias()) {
    return true;
  }
  return lhs->rawName() == rhs->rawName();
}

static bool mergeRewriteCreatedAggregatePart(
    NormalizedQueryPart& previousPart, NormalizedQueryPart& currentPart) {
  if (!previousPart.hasProjectionBody() || !currentPart.hasProjectionBody() ||
      currentPart.hasProjectionBodyPredicate()) {
    return false;
  }
  auto* previous = previousPart.getProjectionBodyUnsafe();
  auto* current = currentPart.getProjectionBodyUnsafe();
  // Moving a rewritten aggregate before DISTINCT changes its input
  // multiplicity. ORDER BY/LIMIT and a WITH predicate are also boundaries.
  if (previous->isDistinct() || previous->hasOrderByExpressions() ||
      !previous->getAggregateExpressions().empty() ||
      previous->hasSkipOrLimit() || previousPart.hasProjectionBodyPredicate() ||
      current->isDistinct() || current->hasOrderByExpressions() ||
      current->hasSkipOrLimit()) {
    return false;
  }

  auto previousProjections = previous->getProjectionExpressions();
  auto currentProjections = current->getProjectionExpressions();
  expression_vector projectionsToAppend;
  for (const auto& projection : currentProjections) {
    const auto alreadyProjected = std::any_of(
        previousProjections.begin(), previousProjections.end(),
        [&](const auto& existing) {
          return sameProjectedOutput(existing, projection);
        });
    if (alreadyProjected) {
      continue;
    }
    if (!containsAggregateExpression(projection)) {
      return false;
    }
    projectionsToAppend.push_back(projection);
  }
  if (projectionsToAppend.empty()) {
    return false;
  }

  // Every carried output must remain a grouping key. Its bound expression
  // can still be an AggregateFunctionExpression computed in an earlier part;
  // previous->getAggregateExpressions().empty() proves it is not computed here.
  // Do not retain dropped outputs as extra grouping dimensions.
  for (const auto& projection : previousProjections) {
    if (std::none_of(currentProjections.begin(), currentProjections.end(),
                    [&](const auto& output) {
                      return sameProjectedOutput(projection, output);
                    })) return false;
  }
  auto groupBy = previous->getGroupByExpressions();
  if (groupBy.empty()) groupBy = previousProjections;
  previousProjections.insert(previousProjections.end(),
                             projectionsToAppend.begin(),
                             projectionsToAppend.end());

  auto previousAggregates = previous->getAggregateExpressions();
  for (const auto& aggregate : current->getAggregateExpressions()) {
    const auto alreadyPresent = std::any_of(
        previousAggregates.begin(), previousAggregates.end(),
        [&](const auto& existing) {
          return sameProjectedOutput(existing, aggregate);
        });
    if (!alreadyPresent) {
      previousAggregates.push_back(aggregate);
    }
  }
  previous->setProjectionExpressions(std::move(previousProjections));
  previous->setGroupByExpressions(std::move(groupBy));
  previous->setAggregateExpressions(std::move(previousAggregates));
  return true;
}

static void collectAggregateExpressions(
    const std::shared_ptr<Expression>& expression,
    expression_vector& aggregates,
    std::unordered_set<std::string>& seenUniqueNames) {
  if (expression == nullptr) {
    return;
  }
  if (expression->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    if (seenUniqueNames.insert(expression->getUniqueName()).second) {
      aggregates.push_back(expression);
    }
    return;
  }
  if (expression->expressionType == ExpressionType::CASE_ELSE) {
    auto* caseExpr = expression->ptrCast<CaseExpression>();
    if (caseExpr != nullptr) {
      for (auto i = 0u; i < caseExpr->getNumCaseAlternatives(); ++i) {
        const auto* alternative = caseExpr->getCaseAlternative(i);
        if (alternative == nullptr) {
          continue;
        }
        collectAggregateExpressions(alternative->whenExpression, aggregates,
                                    seenUniqueNames);
        collectAggregateExpressions(alternative->thenExpression, aggregates,
                                    seenUniqueNames);
      }
      collectAggregateExpressions(caseExpr->getElseExpression(), aggregates,
                                  seenUniqueNames);
    }
    return;
  }
  for (auto i = 0u; i < expression->getNumChildren(); ++i) {
    collectAggregateExpressions(expression->getChild(i), aggregates,
                                seenUniqueNames);
  }
}

static bool referencesPropertyOutsideAggregate(
    const std::shared_ptr<Expression>& expression) {
  if (expression == nullptr ||
      expression->expressionType == ExpressionType::AGGREGATE_FUNCTION) {
    return false;
  }
  if (expression->expressionType == ExpressionType::PROPERTY) {
    return true;
  }
  if (expression->expressionType == ExpressionType::CASE_ELSE) {
    auto* caseExpr = expression->ptrCast<CaseExpression>();
    if (caseExpr != nullptr) {
      for (auto i = 0u; i < caseExpr->getNumCaseAlternatives(); ++i) {
        const auto* alternative = caseExpr->getCaseAlternative(i);
        if (alternative != nullptr &&
            (referencesPropertyOutsideAggregate(
                 alternative->whenExpression) ||
             referencesPropertyOutsideAggregate(
                 alternative->thenExpression))) {
          return true;
        }
      }
      return referencesPropertyOutsideAggregate(caseExpr->getElseExpression());
    }
  }
  for (auto i = 0u; i < expression->getNumChildren(); ++i) {
    if (referencesPropertyOutsideAggregate(expression->getChild(i))) {
      return true;
    }
  }
  return false;
}

// SUM over a finer, already rewritten integer SUM can consume the original
// input directly. Keep the outer aggregate identity: ORDER BY and subsequent
// WITH/RETURN clauses may still refer to it through a bound alias.
static bool collapseIntegerSumRollup(
    main::ClientContext* clientContext, BoundProjectionBody& reading,
    const BoundProjectionBody& rollup) {
  if (reading.isDistinct() || reading.hasOrderByExpressions() ||
      reading.hasSkipOrLimit() || rollup.isDistinct()) {
    return false;
  }
  const auto innerGroups = reading.getGroupByExpressions();
  const auto outerGroups = rollup.getGroupByExpressions();
  if (innerGroups.empty() || outerGroups.empty()) {
    return false;
  }
  for (const auto& group : outerGroups) {
    if (std::none_of(innerGroups.begin(), innerGroups.end(),
                     [&](const auto& inner) {
                       return sameProjectedOutput(group, inner);
                     })) {
      return false;
    }
  }
  const auto isIntegerSum = [](const std::shared_ptr<Expression>& expr) {
    if (expr == nullptr ||
        expr->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
        expr->getNumChildren() != 1 ||
        expr->getDataType().getLogicalTypeID() != LogicalTypeID::INT64) {
      return false;
    }
    const auto* aggregate = expr->constPtrCast<AggregateFunctionExpression>();
    return aggregate->getFunction().name == "SUM" && !aggregate->isDistinct();
  };
  const auto innerAggregates = reading.getAggregateExpressions();
  const auto outerAggregates = rollup.getAggregateExpressions();
  if (outerAggregates.empty()) {
    return false;
  }
  std::unordered_map<std::string, std::shared_ptr<Expression>> replacements;
  expression_vector collapsedAggregates;
  for (const auto& outer : outerAggregates) {
    if (!isIntegerSum(outer)) {
      return false;
    }
    const auto child = outer->getChild(0);
    const auto inner = std::find_if(
        innerAggregates.begin(), innerAggregates.end(),
        [&](const auto& candidate) {
          return sameProjectedOutput(child, candidate);
        });
    if (inner == innerAggregates.end() || !isIntegerSum(*inner)) {
      return false;
    }
    auto collapsed = makeValueAggregateExpression(
        clientContext, (*inner)->getChild(0), outer->getAlias(),
        outer->getParsedName(), (*inner)->getRawNameVariables());
    collapsed->setUniqueName(outer->getUniqueName());
    replacements.emplace(outer->getUniqueName(), collapsed);
    collapsedAggregates.push_back(std::move(collapsed));
  }
  auto projections = rollup.getProjectionExpressions();
  for (auto& projection : projections) {
    const auto replacement = replacements.find(projection->getUniqueName());
    if (replacement != replacements.end()) {
      projection = replacement->second;
    } else if (std::none_of(outerGroups.begin(), outerGroups.end(),
                            [&](const auto& group) {
                              return sameProjectedOutput(projection, group);
                            })) {
      // Keep compound projections and aggregates with other semantics on the
      // existing conservative path rather than partially changing the body.
      return false;
    }
  }
  reading.setProjectionExpressions(std::move(projections));
  reading.setGroupByExpressions(outerGroups);
  reading.setAggregateExpressions(std::move(collapsedAggregates));
  reading.setOrderByExpressions(rollup.getOrderByExpressions(),
                                rollup.getSortingOrders());
  reading.setSkipNumber(rollup.getSkipNumber());
  reading.setLimitNumber(rollup.getLimitNumber());
  return true;
}

static bool collapseAggregateRollupIntoReadingPart(
    main::ClientContext* clientContext, NormalizedQueryPart& readingPart,
    NormalizedQueryPart& rollupPart) {
  if (!readingPart.hasReadingClause() || rollupPart.hasReadingClause() ||
      readingPart.hasUpdatingClause() || rollupPart.hasUpdatingClause() ||
      !readingPart.hasProjectionBody() || !rollupPart.hasProjectionBody() ||
      readingPart.hasProjectionBodyPredicate() ||
      rollupPart.hasProjectionBodyPredicate()) {
    return false;
  }
  auto* reading = readingPart.getProjectionBodyUnsafe();
  auto* rollup = rollupPart.getProjectionBodyUnsafe();
  if (collapseIntegerSumRollup(clientContext, *reading, *rollup)) {
    return true;
  }
  if (reading->isDistinct() || reading->hasOrderByExpressions() ||
      reading->hasSkipOrLimit() || rollup->isDistinct() ||
      rollup->hasOrderByExpressions() || rollup->hasSkipOrLimit()) {
    return false;
  }

  const auto readingProjections = reading->getProjectionExpressions();
  auto collapsedProjections = rollup->getProjectionExpressions();
  const auto allowNestedReplacement = std::none_of(
      collapsedProjections.begin(), collapsedProjections.end(),
      referencesPropertyOutsideAggregate);
  bool replacedAggregateRollup = false;
  for (auto& projection : collapsedProjections) {
    if (containsAggregateExpression(projection) && projection->hasAlias()) {
      const auto replacement = std::find_if(
          readingProjections.begin(), readingProjections.end(),
          [&](const auto& candidate) {
            return candidate != nullptr && candidate->hasAlias() &&
                   candidate->getAlias() == projection->getAlias() &&
                   containsAggregateExpression(candidate);
          });
      if (replacement != readingProjections.end()) {
        projection = *replacement;
        replacedAggregateRollup = true;
      }
    }
    if (!allowNestedReplacement) {
      continue;
    }
    const ExpressionRewriteRule replaceAggregateAlias =
        [&](std::shared_ptr<Expression>& expression) -> bool {
      if (expression == nullptr || !expression->hasAlias() ||
          (expression->expressionType != ExpressionType::AGGREGATE_FUNCTION &&
           expression->expressionType != ExpressionType::VARIABLE)) {
        return false;
      }
      const auto replacement = std::find_if(
          readingProjections.begin(), readingProjections.end(),
          [&](const auto& candidate) {
            return candidate != nullptr && candidate->hasAlias() &&
                   candidate->getAlias() == expression->getAlias() &&
                   containsAggregateExpression(candidate);
          });
      if (replacement == readingProjections.end()) {
        return false;
      }
      expression = *replacement;
      replacedAggregateRollup = true;
      return true;
    };
    rewriteExpressionTree(projection, replaceAggregateAlias);
  }
  if (!replacedAggregateRollup) {
    return false;
  }

  auto collapsedGroupBy = rollup->getGroupByExpressions();
  for (auto& groupBy : collapsedGroupBy) {
    const auto replacement = std::find_if(
        readingProjections.begin(), readingProjections.end(),
        [&](const auto& candidate) {
          return sameProjectedOutput(candidate, groupBy) &&
                 !containsAggregateExpression(candidate);
        });
    if (replacement != readingProjections.end()) {
      groupBy = *replacement;
    }
  }

  expression_vector collapsedAggregates;
  std::unordered_set<std::string> seenAggregateUniqueNames;
  for (const auto& projection : collapsedProjections) {
    collectAggregateExpressions(projection, collapsedAggregates,
                                seenAggregateUniqueNames);
  }
  if (collapsedAggregates.empty()) {
    return false;
  }

  reading->setProjectionExpressions(std::move(collapsedProjections));
  reading->setGroupByExpressions(std::move(collapsedGroupBy));
  reading->setAggregateExpressions(std::move(collapsedAggregates));
  return true;
}

// Once a FILL removes the reading clause, grouping again by all keys of
// the immediately preceding aggregate produces singleton groups. An integer
// SUM of the non-null FILL value can therefore be projected directly. Keep
// the first grouping: duplicate prefix paths must still multiply its counts.
// identityAggregates additionally requires a semantic singleton proof for the
// whole aggregate input: over exactly one row, SUM/MIN/MAX/AVG of a value equal
// that value for any type, so the FILL-specific child shape is not needed.
static bool projectSingletonFillSums(
    BoundProjectionBody* current, bool allowMaximum = false,
    std::shared_ptr<Expression>* predicate = nullptr,
    bool identityAggregates = false) {
  const auto aggregates = current->getAggregateExpressions();
  if (aggregates.empty()) {
    return false;
  }
  std::unordered_map<std::string, std::shared_ptr<Expression>> replacements;
  for (const auto& expression : aggregates) {
    if (expression == nullptr ||
        expression->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
        expression->getNumChildren() != 1) {
      return false;
    }
    const auto* aggregate = expression->constPtrCast<AggregateFunctionExpression>();
    const auto child = expression->getChild(0);
    const auto& functionName = aggregate->getFunction().name;
    if (aggregate->isDistinct()) {
      return false;
    }
    if (identityAggregates) {
      const bool identityFunction = functionName == "SUM" ||
                                    functionName == "MAX" ||
                                    functionName == "MIN" ||
                                    functionName == "AVG";
      if (!identityFunction ||
          expression->getDataType().getLogicalTypeID() !=
              child->getDataType().getLogicalTypeID()) {
        return false;
      }
    } else if (expression->getDataType().getLogicalTypeID() !=
                   LogicalTypeID::INT64 ||
               (functionName != "SUM" &&
                !(allowMaximum && functionName == "MAX")) ||
               child->expressionType != ExpressionType::CASE_ELSE ||
               !child->getUniqueName().starts_with("idx_coalesce_zero(")) {
      return false;
    }
    auto replacement = deepCopyShared(child);
    replacement->setUniqueName(expression->getUniqueName());
    replacement->setParsedName(expression->getParsedName());
    if (expression->hasAlias()) {
      replacement->setAlias(expression->getAlias());
    }
    replacements.emplace(expression->getUniqueName(), std::move(replacement));
  }
  const ExpressionRewriteRule rule =
      [&](std::shared_ptr<Expression>& expression) -> bool {
    if (expression == nullptr) {
      return true;
    }
    const auto replacement = replacements.find(expression->getUniqueName());
    if (replacement == replacements.end()) {
      return false;
    }
    expression = deepCopyShared(replacement->second);
    return true;
  };
  auto projections = current->getProjectionExpressions();
  for (auto& expression : projections) {
    rewriteExpressionTree(expression, rule);
  }
  auto orderBy = current->getOrderByExpressions();
  for (auto& expression : orderBy) {
    rewriteExpressionTree(expression, rule);
  }
  current->setProjectionExpressions(std::move(projections));
  current->setOrderByExpressions(std::move(orderBy), current->getSortingOrders());
  current->setGroupByExpressions({});
  current->setAggregateExpressions({});
  if (predicate != nullptr && *predicate != nullptr) {
    // The predicate is evaluated after this projection. Inline a FILL value
    // (so scan pushdown can use it) only when every variable it reads is
    // still projected; otherwise read the former aggregate's output column.
    std::unordered_set<std::string> projected;
    for (const auto& expression : current->getProjectionExpressions()) {
      if (expression != nullptr)
        projected.insert(expression->getUniqueName());
    }
    const ExpressionRewriteRule predicateRule =
        [&](std::shared_ptr<Expression>& expression) -> bool {
      if (expression == nullptr)
        return true;
      const auto replacement = replacements.find(expression->getUniqueName());
      if (replacement == replacements.end())
        return false;
      const auto& value = replacement->second;
      const auto dependencies = collectDependentVarNames(value);
      if (std::all_of(
              dependencies.begin(), dependencies.end(),
              [&](const auto& name) { return projected.contains(name); })) {
        expression = deepCopyShared(value);
      } else {
        expression = makeProjectionAliasReference(
            *value,
            value->hasAlias() ? value->getAlias() : value->getUniqueName());
      }
      return true;
    };
    rewriteExpressionTree(*predicate, predicateRule);
  }
  LOG(INFO) << "Projected proven-singleton FILL aggregation";
  return true;
}

// A null-to-zero count compared strictly with zero cannot pass for a NULL
// property. Expose the stored property so ordinary scan predicate pushdown can
// evaluate the filter. Equality/non-strict comparisons retain their NULL case.
static bool simplifyStrictZeroFillPredicate(std::shared_ptr<Expression>& e) {
  if (!e) return false;
  // FALSE and NULL both reject a row here, but are not interchangeable beneath
  // NOT, IS NULL, or a scalar expression. Descend only through positive AND/OR.
  if (e->expressionType == ExpressionType::AND ||
      e->expressionType == ExpressionType::OR) {
    bool changed = false;
    for (common::idx_t i = 0; i < e->getNumChildren(); ++i) {
      auto child = e->getChild(i);
      changed |= simplifyStrictZeroFillPredicate(child);
      e->setChild(i, child);
    }
    return changed;
  }
  if (e->getNumChildren() != 2 ||
      (e->expressionType != ExpressionType::GREATER_THAN &&
       e->expressionType != ExpressionType::LESS_THAN &&
       e->expressionType != ExpressionType::NOT_EQUALS)) return false;
  for (common::idx_t side = 0; side < 2; ++side) {
    const auto value = e->getChild(side);
    const auto zero = e->getChild(1 - side);
    if (value->expressionType != ExpressionType::CASE_ELSE ||
        zero->expressionType != ExpressionType::LITERAL) continue;
    const auto* literal = zero->constPtrCast<LiteralExpression>();
    if (literal->isNull() || literal->getValue().toString() != "0") continue;
    const auto* coalesce = value->constPtrCast<CaseExpression>();
    if (coalesce->getNumCaseAlternatives() != 1 ||
        coalesce->getElseExpression()->expressionType != ExpressionType::PROPERTY)
      continue;
    const auto* alternative = coalesce->getCaseAlternative(0);
    const auto test = alternative->whenExpression;
    const auto fallback = alternative->thenExpression;
    if (test->expressionType != ExpressionType::IS_NULL ||
        test->getNumChildren() != 1 ||
        test->getChild(0)->getUniqueName() != coalesce->getElseExpression()->getUniqueName() ||
        fallback->expressionType != ExpressionType::LITERAL ||
        fallback->constPtrCast<LiteralExpression>()->isNull() ||
        fallback->constPtrCast<LiteralExpression>()->getValue().toString() != "0")
      continue;
    e->setChild(side, deepCopyShared(coalesce->getElseExpression()));
    return true;
  }
  return false;
}

// Only callers with a semantic singleton proof may remove MAX. The linear
// rollup rewrite continues to accept SUM alone, since MAX is not additive.
// identityAggregates is passed only together with a proof that the aggregate
// input is at most one row per group.
static bool projectSingletonFillPart(NormalizedQueryPart& part,
                                     bool identityAggregates = false) {
  auto predicate = part.getProjectionBodyPredicate();
  if (!projectSingletonFillSums(part.getProjectionBodyUnsafe(), true,
                                &predicate, identityAggregates)) {
    return false;
  }
  simplifyStrictZeroFillPredicate(predicate);
  part.setProjectionBodyPredicate(predicate);
  return true;
}

static bool removeSingletonFillSums(
    const NormalizedQueryPart& previousPart, NormalizedQueryPart& currentPart) {
  if (!previousPart.hasProjectionBody() || !currentPart.hasProjectionBody() ||
      previousPart.hasUpdatingClause() || currentPart.hasUpdatingClause() ||
      currentPart.hasReadingClause()) {
    return false;
  }
  const auto* previous = previousPart.getProjectionBody();
  auto* current = currentPart.getProjectionBodyUnsafe();
  if (!previous->hasAggregateExpressions() || current->isDistinct()) {
    return false;
  }
  const auto keys = previous->getGroupByExpressions();
  const auto projected = previous->getProjectionExpressions();
  const auto groups = current->getGroupByExpressions();
  if (keys.empty()) {
    return false;
  }
  const auto containsIdentity = [](const expression_vector& expressions,
                                   const std::shared_ptr<Expression>& key) {
    return key != nullptr && std::any_of(
        expressions.begin(), expressions.end(), [&](const auto& expression) {
          return expression != nullptr &&
                 expression->getUniqueName() == key->getUniqueName();
        });
  };
  for (const auto& key : keys) {
    if (!containsIdentity(projected, key) || !containsIdentity(groups, key)) {
      return false;
    }
  }
  return projectSingletonFillPart(currentPart);
}

// A PK equality to a scalar parameter/literal proves at most one row. This
// is a semantic bound, never an estimated cardinality. Do not infer it from
// OR predicates, non-key properties, relationship patterns or multiple labels.
struct PinnedPrimaryKey {
  std::string nodeUniqueName;
  std::string propertyName;
  std::string valueKey;
};

static std::string pinnedKeyValue(const std::shared_ptr<Expression>& value) {
  if (value == nullptr) return {};
  if (value->expressionType == ExpressionType::LITERAL) {
    const auto* literal = value->constPtrCast<LiteralExpression>();
    if (literal->isNull()) return {};
    return "literal:" +
           std::to_string(static_cast<int>(value->getDataType().getLogicalTypeID())) +
           ":" + literal->getValue().toString();
  }
  if (value->expressionType == ExpressionType::PARAMETER) {
    return "parameter:" + value->getUniqueName();
  }
  return {};
}

static bool matchSingleBoundNodeScanKey(const BoundReadingClause& clause,
                                        PinnedPrimaryKey& key) {
  if (clause.getClauseType() != ClauseType::MATCH) return false;
  const auto& match = clause.constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH) return false;
  const auto* graphs = match.getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) return false;
  const auto* graph = graphs->getQueryGraph(0);
  if (graph->getNumQueryNodes() != 1 || graph->getNumQueryRels() != 0) return false;
  const auto node = graph->getQueryNode(common::idx_t{0});
  if (node->getNumEntries() != 1) return false;
  for (const auto& predicate : clause.getConjunctivePredicates()) {
    if (predicate->expressionType != ExpressionType::EQUALS ||
        predicate->getNumChildren() != 2) continue;
    for (common::idx_t side = 0; side < 2; ++side) {
      const auto keyExpression = predicate->getChild(side);
      const auto value = predicate->getChild(1 - side);
      if (keyExpression->expressionType != ExpressionType::PROPERTY) continue;
      const auto* property = keyExpression->constPtrCast<PropertyExpression>();
      if (property->getVariableName() != node->getUniqueName() ||
          !property->isPrimaryKey()) continue;
      auto valueKey = pinnedKeyValue(value);
      if (valueKey.empty()) continue;
      key = {property->getVariableName(), property->getPropertyName(), valueKey};
      return true;
    }
  }
  return false;
}

static bool isSingleBoundNodeScan(const BoundReadingClause& clause) {
  PinnedPrimaryKey key;
  return matchSingleBoundNodeScanKey(clause, key);
}

// A rewritten OPTIONAL_MATCH FILL guard is CASE WHEN <optional predicate>
// THEN <fill value> ELSE <missing> END. When a mandatory single-node PK scan
// already fixes that predicate for every downstream row, the ELSE branch is
// unreachable and the guard collapses to its THEN value.
static bool isPinnedKeyEquality(const std::shared_ptr<Expression>& predicate,
                                const PinnedPrimaryKey& pinned) {
  if (predicate == nullptr ||
      predicate->expressionType != ExpressionType::EQUALS ||
      predicate->getNumChildren() != 2) return false;
  for (common::idx_t side = 0; side < 2; ++side) {
    const auto& key = predicate->getChild(side);
    const auto& value = predicate->getChild(1 - side);
    if (key->expressionType != ExpressionType::PROPERTY) continue;
    const auto* property = key->constPtrCast<PropertyExpression>();
    if (property->getVariableName() != pinned.nodeUniqueName ||
        property->getPropertyName() != pinned.propertyName) continue;
    if (pinnedKeyValue(value) == pinned.valueKey) return true;
  }
  return false;
}

static void stripImpliedFillGuards(
    std::shared_ptr<Expression>& expression,
    const std::vector<PinnedPrimaryKey>& pinned) {
  if (expression == nullptr || pinned.empty()) return;
  const ExpressionRewriteRule rule =
      [&](std::shared_ptr<Expression>& current) -> bool {
    if (current == nullptr ||
        current->expressionType != ExpressionType::CASE_ELSE ||
        !current->getUniqueName().ends_with("_fill_optional_guard")) {
      return false;
    }
    auto* caseExpr = current->ptrCast<CaseExpression>();
    if (caseExpr == nullptr || caseExpr->getNumCaseAlternatives() != 1) {
      return false;
    }
    const auto& alternative = caseExpr->getCaseAlternative(0);
    const bool implied = std::any_of(
        pinned.begin(), pinned.end(), [&](const auto& key) {
          return isPinnedKeyEquality(alternative->whenExpression, key);
        });
    if (!implied) return false;
    // The guard itself is never projected by name; keep the wrapped value's
    // identity instead of reusing the "_fill_optional_guard" unique name.
    current = deepCopyShared(alternative->thenExpression);
    return true;
  };
  rewriteExpressionTree(expression, rule);
}

// Strip every guard whose predicate a preceding mandatory PK scan has pinned.
// Must run before any singleton fold, which would rename the guard to the
// aggregate's unique name.
static void stripPinnedFillGuards(NormalizedSingleQuery& query) {
  std::vector<PinnedPrimaryKey> pinned;
  for (common::idx_t i = 0; i < query.getNumQueryParts(); ++i) {
    auto* part = query.getQueryPartUnsafe(i);
    for (common::idx_t j = 0; j < part->getNumReadingClause(); ++j) {
      PinnedPrimaryKey key;
      if (matchSingleBoundNodeScanKey(*part->getReadingClause(j), key)) {
        pinned.push_back(std::move(key));
      }
    }
    if (!part->hasProjectionBody() || pinned.empty()) continue;
    auto* body = part->getProjectionBodyUnsafe();
    auto projections = body->getProjectionExpressions();
    for (auto& expression : projections) {
      stripImpliedFillGuards(expression, pinned);
    }
    body->setProjectionExpressions(std::move(projections));
    auto aggregates = body->getAggregateExpressions();
    for (auto& expression : aggregates) {
      stripImpliedFillGuards(expression, pinned);
    }
    body->setAggregateExpressions(std::move(aggregates));
    auto orderBy = body->getOrderByExpressions();
    for (auto& expression : orderBy) {
      stripImpliedFillGuards(expression, pinned);
    }
    body->setOrderByExpressions(std::move(orderBy), body->getSortingOrders());
    if (part->hasProjectionBodyPredicate()) {
      auto predicate = part->getProjectionBodyPredicate();
      stripImpliedFillGuards(predicate, pinned);
      part->setProjectionBodyPredicate(predicate);
    }
  }
}

static void removeBoundSingletonFillSums(NormalizedSingleQuery& query) {
  bool atMostOne = true;  // The initial query input is one empty tuple.
  for (common::idx_t i = 0; i < query.getNumQueryParts(); ++i) {
    auto* part = query.getQueryPartUnsafe(i);
    if (part->hasUpdatingClause()) { atMostOne = false; continue; }
    for (common::idx_t j = 0; j < part->getNumReadingClause(); ++j) {
      atMostOne = atMostOne &&
                   isSingleBoundNodeScan(*part->getReadingClause(j));
    }
    if (!part->hasProjectionBody()) continue;
    auto* body = part->getProjectionBodyUnsafe();
    // Grouped empty input remains empty when projected. Global SUM must stay:
    // its empty-input row would otherwise disappear.
    if (atMostOne && !body->getGroupByExpressions().empty() &&
        !body->isDistinct() && projectSingletonFillPart(*part, true)) {
      LOG(INFO) << "Projected FILL aggregation on proven at-most-one PK-bound input";
    }
    if (!body->getAggregateExpressions().empty() &&
        body->getGroupByExpressions().empty()) atMostOne = true;
  }
}

// A first mandatory scan of one node produces one row per node identity.
// After an OPTIONAL FILL is replaced by its non-null count, a grouping that
// retains that identity is singleton. Do not apply to relationships, multiple
// patterns, OPTIONAL scans, updates, or global aggregates (including empty input).
static bool removeFirstUniqueScanFillSums(NormalizedQueryPart& part) {
  if (!part.hasProjectionBody() || part.hasUpdatingClause() ||
      part.getNumReadingClause() != 1) {
    return false;
  }
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) return false;
  const auto* match = clause->constPtrCast<BoundMatchClause>();
  if (match->getMatchClauseType() != MatchClauseType::MATCH) return false;
  const auto* graphs = match->getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) return false;
  const auto* graph = graphs->getQueryGraph(0);
  if (graph->getNumQueryNodes() != 1 || graph->getNumQueryRels() != 0) return false;
  auto* body = part.getProjectionBodyUnsafe();
  if (body->isDistinct()) return false;
  const auto groups = body->getGroupByExpressions();
  const auto node = graph->getQueryNode(common::idx_t{0});
  if (groups.size() != 1 || groups[0] == nullptr ||
      groups[0]->getUniqueName() != node->getUniqueName()) return false;
  // A bare scan emits each node exactly once, so every group holds one row.
  return projectSingletonFillPart(part, true);
}

// A first mandatory MATCH of exactly one directed FILL pair edge produces one
// row per stored edge. When every stored column of the only FILL that writes
// that table is an aggregate, the FILL grouped by its (src, dst) keys, so each
// endpoint pair stores one edge. A grouping that retains both endpoints is
// then singleton, and its SUM of the FILL value is the value itself. Any other
// reading clause, an earlier part, or an undirected match could repeat a pair.
static bool removeFirstUniquePairEdgeFillSums(NormalizedQueryPart& part,
                                              main::ClientContext* clientContext) {
  if (clientContext == nullptr || !part.hasProjectionBody() || part.hasUpdatingClause() ||
      part.getNumReadingClause() != 1) return false;
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) return false;
  const auto* match = clause->constPtrCast<BoundMatchClause>();
  if (match->getMatchClauseType() != MatchClauseType::MATCH) return false;
  const auto* graphs = match->getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) return false;
  const auto* graph = graphs->getQueryGraph(0);
  if (graph->getNumQueryNodes() != 2 || graph->getNumQueryRels() != 1) return false;
  const auto rel = graph->getQueryRel(common::idx_t{0});
  if (rel->isRecursive() || rel->getNumEntries() != 1 ||
      rel->getDirectionType() != RelDirectionType::SINGLE) return false;
  const auto tableID = rel->getEntries()[0]->getTableID();
  auto* body = part.getProjectionBodyUnsafe();
  if (body->isDistinct()) return false;
  const auto groups = body->getGroupByExpressions();
  const auto grouped = [&](const std::shared_ptr<NodeExpression>& node) {
    return std::any_of(groups.begin(), groups.end(), [&](const auto& group) {
      return group != nullptr && group->getUniqueName() == node->getUniqueName();
    });
  };
  if (!grouped(rel->getSrcNode()) || !grouped(rel->getDstNode())) return false;
  auto* catalog = clientContext->getCatalog();
  uint32_t writers = 0;
  bool pairAggregate = false, countsOnly = false;
  for (auto* entry : catalog->getExtendedIndexEntries(clientContext->getTransaction())) {
    const auto& info = entry->getAuxInfo().cast<FillIndexAuxInfo>();
    auto* target = catalog::resolveFillTargetTable(info, *clientContext);
    if (target == nullptr || target->getTableID() != tableID) continue;
    ++writers;
    const auto& columns = info.getIndexColumnInfos();
    pairAggregate = info.getFillType() == FillEntryType::REL && info.isRewriteReady() &&
        !catalog->isExtendedIndexBuilding(entry->getName()) && !info.isVariadicRelIndex() &&
        !columns.empty() && std::all_of(columns.begin(), columns.end(), [](const auto& column) {
          return column != nullptr && column->columnType == IndexColumnType::REL_AGGREGATE;
        });
    countsOnly = pairAggregate && std::all_of(columns.begin(), columns.end(), [](const auto& column) {
      const auto& aggregate = static_cast<const RelIndexColnumInfo&>(*column);
      auto name = aggregate.aggregateFuncName;
      std::transform(name.begin(), name.end(), name.begin(), [](unsigned char c) { return std::toupper(c); });
      return name == "COUNT" || name == "COUNT_STAR";
    });
  }
  if (writers != 1 || !pairAggregate) return false;
  if (!projectSingletonFillPart(part)) return false;
  LOG(INFO) << "Projected FILL SUM over unique aggregate pair edges: "
            << rel->getEntries()[0]->getName();
  // The FILL wrote a COUNT on every edge it created, and the mandatory MATCH
  // reads only existing edges, so the null-to-zero guard is the value itself.
  if (countsOnly) {
    const auto relName = rel->getUniqueName();
    const ExpressionRewriteRule bare = [&](std::shared_ptr<Expression>& e) -> bool {
      if (e == nullptr || e->expressionType != ExpressionType::CASE_ELSE) return false;
      const auto* guard = e->constPtrCast<CaseExpression>();
      const auto value = guard->getElseExpression();
      if (guard->getNumCaseAlternatives() != 1 || value->expressionType != ExpressionType::PROPERTY ||
          value->constCast<PropertyExpression>().getVariableName() != relName) return false;
      const auto* alternative = guard->getCaseAlternative(0);
      if (alternative->whenExpression->expressionType != ExpressionType::IS_NULL ||
          alternative->thenExpression->expressionType != ExpressionType::LITERAL) return false;
      auto stored = deepCopyShared(value);
      stored->setUniqueName(e->getUniqueName());
      if (e->hasAlias()) stored->setAlias(e->getAlias());
      e = std::move(stored);
      return true;
    };
    auto* body = part.getProjectionBodyUnsafe();
    auto projections = body->getProjectionExpressions();
    for (auto& e : projections) rewriteExpressionTree(e, bare);
    body->setProjectionExpressions(std::move(projections));
  }
  return true;
}

// The initial mandatory scan has proved one row per node. Inline only pure
// FILL null-to-zero projections into the final mandatory MATCH of that node.
// CASE WHEN coalesce(p,0)<>0 THEN coalesce(p,0) ELSE fallback END
// equals CASE WHEN p<>0 THEN p ELSE fallback END, including NULL p.
static bool simplifyNonzeroFillCase(std::shared_ptr<Expression>& e) {
  if (!e || e->expressionType!=ExpressionType::CASE_ELSE) return false;
  auto* outer=e->ptrCast<CaseExpression>();
  if (outer->getNumCaseAlternatives()!=1) return false;
  auto* alt=outer->getCaseAlternative(0);
  auto& predicate=alt->whenExpression;
  if (predicate->expressionType!=ExpressionType::NOT_EQUALS || predicate->getNumChildren()!=2) return false;
  const auto input=predicate->getChild(0);const auto zero=predicate->getChild(1);
  if(input->expressionType!=ExpressionType::CASE_ELSE || zero->expressionType!=ExpressionType::LITERAL ||
     zero->constPtrCast<LiteralExpression>()->isNull() || zero->constPtrCast<LiteralExpression>()->getValue().toString()!="0" ||
     input->getUniqueName()!=alt->thenExpression->getUniqueName()) return false;
  const auto* coalesce=input->constPtrCast<CaseExpression>();
  if(coalesce->getNumCaseAlternatives()!=1 || coalesce->getElseExpression()->expressionType!=ExpressionType::PROPERTY) return false;
  const auto* ca=coalesce->getCaseAlternative(0);
  if(ca->whenExpression->expressionType!=ExpressionType::IS_NULL || ca->whenExpression->getNumChildren()!=1 ||
     ca->whenExpression->getChild(0)->getUniqueName()!=coalesce->getElseExpression()->getUniqueName() ||
     ca->thenExpression->expressionType!=ExpressionType::LITERAL || ca->thenExpression->constPtrCast<LiteralExpression>()->isNull() ||
     ca->thenExpression->constPtrCast<LiteralExpression>()->getValue().toString()!="0") return false;
  predicate->setChild(0,deepCopyShared(coalesce->getElseExpression()));
  alt->thenExpression=deepCopyShared(coalesce->getElseExpression());
  LOG(INFO)<<"Simplified null-safe nonzero FILL count CASE";
  return true;
}

static bool inlineUniqueScanFillProjections(NormalizedSingleQuery& query) {
  const auto count=query.getNumQueryParts();
  if(count<2) return false;
  const auto* first=query.getQueryPart(0);
  if(first->getNumReadingClause()!=1 || first->getReadingClause(0)->hasPredicate()) return false;
  const auto* fm=first->getReadingClause(0)->constPtrCast<BoundMatchClause>();
  const auto anchor=fm->getQueryGraphCollection()->getQueryGraph(0)->getQueryNode(common::idx_t{0});
  auto* last=query.getQueryPartUnsafe(count-1);
  if(last->hasUpdatingClause() || last->hasProjectionBodyPredicate() || last->getNumReadingClause()!=1 || !last->hasProjectionBody()) return false;
  const auto* reading=last->getReadingClause(0);
  if(reading->getClauseType()!=ClauseType::MATCH || reading->hasPredicate()) return false;
  const auto* match=reading->constPtrCast<BoundMatchClause>();
  if(match->getMatchClauseType()!=MatchClauseType::MATCH) return false;
  const auto nodes=match->getQueryGraphCollection()->getQueryNodes();
  if(std::none_of(nodes.begin(),nodes.end(),[&](const auto& n){return n->getUniqueName()==anchor->getUniqueName();})) return false;
  std::unordered_map<std::string,std::shared_ptr<Expression>> replacements;
  const ExpressionRewriteRule rule=[&](std::shared_ptr<Expression>& e){
    if(!e) return true;
    const auto it=replacements.find(e->getUniqueName());
    if(it==replacements.end()) return false;
    e=deepCopyShared(it->second);return true;
  };
  for(common::idx_t i=0;i+1<count;++i){
    const auto* part=query.getQueryPart(i);
    if(!part->hasProjectionBody() || part->hasUpdatingClause() || part->hasProjectionBodyPredicate() || (i>0 && part->hasReadingClause())) return false;
    const auto* body=part->getProjectionBody();
    if(body->hasAggregateExpressions() || body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit()) return false;
    for(const auto& raw:body->getProjectionExpressions()){
      if(ExpressionUtil::isNodePattern(*raw)){
        if(raw->getUniqueName()!=anchor->getUniqueName()) return false;
        continue;
      }
      auto e=deepCopyShared(raw);rewriteExpressionTree(e,rule);
      if(e->expressionType!=ExpressionType::CASE_ELSE) return false;
      const auto* ce=e->constPtrCast<CaseExpression>();
      if(ce->getNumCaseAlternatives()!=1 || ce->getElseExpression()->expressionType!=ExpressionType::PROPERTY) return false;
      const auto* alt=ce->getCaseAlternative(0);
      if(alt->whenExpression->expressionType!=ExpressionType::IS_NULL || alt->whenExpression->getNumChildren()!=1 ||
         alt->whenExpression->getChild(0)->getUniqueName()!=ce->getElseExpression()->getUniqueName() ||
         alt->thenExpression->expressionType!=ExpressionType::LITERAL || alt->thenExpression->constPtrCast<LiteralExpression>()->isNull() ||
         alt->thenExpression->constPtrCast<LiteralExpression>()->getValue().toString()!="0") return false;
      replacements[raw->getUniqueName()]=std::move(e);
    }
  }
  auto* body=last->getProjectionBodyUnsafe();
  if(body->isDistinct() || body->hasSkipOrLimit() || body->hasOrderByExpressions() || !body->getGroupByExpressions().empty()) return false;
  auto projections=body->getProjectionExpressions();auto aggregates=body->getAggregateExpressions();
  for(auto& e:projections) rewriteExpressionTree(e,rule);
  for(auto& e:aggregates) rewriteExpressionTree(e,rule);
  for(auto& e:projections) rewriteExpressionTree(e,simplifyNonzeroFillCase);
  for(auto& e:aggregates) rewriteExpressionTree(e,simplifyNonzeroFillCase);
  body->setProjectionExpressions(std::move(projections));body->setAggregateExpressions(std::move(aggregates));
  for(common::idx_t i=0;i+1<count;++i) query.removeQueryPart(0);
  LOG(INFO)<<"Inlined deterministic FILL counts across unique-node projections";
  return true;
}

// A conditional outer SUM is linear in groupedWeight. Distribute the inner
// SUM over the following mandatory join. No FILL edge uniqueness is assumed.
static bool removeLinearConditionalFillRollup(NormalizedSingleQuery& query){
  if(query.getNumQueryParts()!=2) return false;
  auto* first=query.getQueryPartUnsafe(0);const auto* last=query.getQueryPart(1);
  for(const auto* part:{static_cast<const NormalizedQueryPart*>(first),last}){
    if(!part->hasProjectionBody() || part->hasUpdatingClause() || part->hasProjectionBodyPredicate() || part->getNumReadingClause()!=1) return false;
    const auto* body=part->getProjectionBody();const auto* clause=part->getReadingClause(0);
    if(body->isDistinct() || body->hasSkipOrLimit() || body->hasOrderByExpressions() || clause->hasPredicate() ||
       clause->getClauseType()!=ClauseType::MATCH || clause->constPtrCast<BoundMatchClause>()->getMatchClauseType()!=MatchClauseType::MATCH) return false;
  }
  const auto* gc=first->getReadingClause(0)->constPtrCast<BoundMatchClause>()->getQueryGraphCollection();
  if(gc->getNumQueryGraphs()!=1) return false;
  const auto* graph=gc->getQueryGraph(0);
  if(graph->getNumQueryNodes()!=2 || graph->getNumQueryRels()!=1) return false;
  auto* fb=first->getProjectionBodyUnsafe();const auto groups=fb->getGroupByExpressions();
  if(groups.size()!=2) return false;
  for(const auto& node:graph->getQueryNodes()){
    if(std::none_of(groups.begin(),groups.end(),[&](const auto& e){return e && e->getUniqueName()==node->getUniqueName();})) return false;
  }
  const auto weights=fb->getAggregateExpressions();const auto* finalBody=last->getProjectionBody();const auto finals=finalBody->getAggregateExpressions();
  if(weights.size()!=1 || finals.size()!=1 || !finalBody->getGroupByExpressions().empty() || finalBody->getProjectionExpressions().size()!=1) return false;
  const auto* sum=finals[0]->constPtrCast<AggregateFunctionExpression>();
  if(sum->getFunction().name!="SUM" || sum->isDistinct() || sum->getNumChildren()!=1) return false;
  const auto child=sum->getChild(0);
  if(child->expressionType!=ExpressionType::CASE_ELSE) return false;
  const auto* ce=child->constPtrCast<CaseExpression>();
  if(ce->getNumCaseAlternatives()!=1 || ce->getElseExpression()->expressionType!=ExpressionType::LITERAL) return false;
  const auto* zero=ce->getElseExpression()->constPtrCast<LiteralExpression>();
  if(zero->isNull() || zero->getValue().toString()!="0") return false;
  const auto* alt=ce->getCaseAlternative(0);
  if(alt->thenExpression->getUniqueName()!=weights[0]->getUniqueName() || alt->whenExpression->expressionType!=ExpressionType::NOT_EQUALS || alt->whenExpression->getNumChildren()!=2) return false;
  for(common::idx_t i=0;i<2;++i) if(!ExpressionUtil::isNodePattern(*alt->whenExpression->getChild(i)) && alt->whenExpression->getChild(i)->expressionType!=ExpressionType::PROPERTY) return false;
  if(!projectSingletonFillSums(fb)) return false;
  // Only the final linear SUM consumes this value. SUM ignores NULL, so
  // property NULL and zero contribute equally; avoid evaluating coalesce for
  // every suffix row. No predicate or non-linear use of weight is permitted.
  auto projections=fb->getProjectionExpressions();
  for(auto& e:projections) {
    if(e->getUniqueName()!=weights[0]->getUniqueName()) continue;
    const auto property=e->constPtrCast<CaseExpression>()->getElseExpression();
    auto replacement=deepCopyShared(property);
    replacement->setUniqueName(e->getUniqueName());replacement->setParsedName(e->getParsedName());
    if(e->hasAlias()) replacement->setAlias(e->getAlias());
    e=std::move(replacement);
  }
  fb->setProjectionExpressions(std::move(projections));
  LOG(INFO)<<"Distributed linear conditional FILL rollup across mandatory MATCH";
  return true;
}

// A complete-group materialization is a scalar lookup on one typed graph key.
// Discover it from the registered source and the original bound query; no
// generation-time Usage, binding map or rewritten query is supplied here.
// Stage SUM(CASE WHEN freshNode IS NOT NULL AND P(freshNode) THEN 1
// ELSE 0 END) as an optional P-filtered COUNT(freshNode). Only retained input
// bindings may be grouping keys. Dropped rows therefore contribute zero to
// exactly the same groups, including unmatched optional rows and duplicate
// input paths. Commit this normalization only when an existing FILL matches.
struct ConditionalOptionalCountStage {
  BoundProjectionBody originalBody;
  BoundMatchClause* match;
};

static std::optional<ConditionalOptionalCountStage> stageConditionalOptionalCount(
    NormalizedSingleQuery& query, uint32_t position, Binder* binder,
    main::ClientContext* context) {
  if (position == 0) return std::nullopt;
  auto* part = query.getQueryPartUnsafe(position);
  const auto* previous = query.getQueryPart(position - 1);
  if (!previous->hasProjectionBody() || !part->hasProjectionBody() ||
      part->getNumReadingClause() != 1 || part->hasProjectionBodyPredicate()) return std::nullopt;
  auto* clause = part->getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) return std::nullopt;
  auto& match = clause->cast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
      match.hasPredicate() || match.hasHint() ||
      match.getQueryGraphCollection()->getNumQueryGraphs() != 1) return std::nullopt;
  const auto* graph = match.getQueryGraphCollection()->getQueryGraph(0);
  if (graph->getNumQueryNodes() != 2 || graph->getNumQueryRels() != 1 ||
      graph->getQueryRels()[0]->isRecursive()) return std::nullopt;
  const auto* body = part->getProjectionBody();
  const auto aggregates = body->getAggregateExpressions();
  if (aggregates.size() != 1 || body->hasOrderByExpressions() || body->hasSkipOrLimit() ||
      aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
      !aggregates[0]->hasAlias()) return std::nullopt;
  const auto& aggregate = aggregates[0]->constCast<AggregateFunctionExpression>();
  if (aggregate.getFunction().name != "SUM" || aggregate.isDistinct() ||
      aggregate.getNumChildren() != 1 ||
      aggregate.getDataType().getLogicalTypeID() != LogicalTypeID::INT64 ||
      aggregate.getChild(0)->expressionType != ExpressionType::CASE_ELSE) return std::nullopt;
  const auto& guarded = aggregate.getChild(0)->constCast<CaseExpression>();
  const auto integer = [](const std::shared_ptr<Expression>& e, int64_t expected) {
    return e && e->expressionType == ExpressionType::LITERAL &&
        e->getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
        !e->constCast<LiteralExpression>().isNull() &&
        e->constCast<LiteralExpression>().getValue().getValue<int64_t>() == expected;
  };
  if (guarded.getNumCaseAlternatives() != 1 || !integer(guarded.getElseExpression(), 0) ||
      !integer(guarded.getCaseAlternative(0)->thenExpression, 1)) return std::nullopt;
  std::unordered_set<std::string> visible;
  for (const auto& e : previous->getProjectionBody()->getProjectionExpressions())
    if (e->expressionType == ExpressionType::PATTERN && e->getDataType().getLogicalTypeID() == LogicalTypeID::NODE)
      visible.insert(e->getUniqueName());
  expression_vector terms;
  std::function<void(const std::shared_ptr<Expression>&)> flatten = [&](const auto& e) {
    if (e->expressionType == ExpressionType::AND) {
      for (const auto& c : e->getChildren()) flatten(c);
    } else terms.push_back(e);
  };
  flatten(guarded.getCaseAlternative(0)->whenExpression);
  std::shared_ptr<Expression> counted;
  expression_vector predicates;
  for (const auto& term : terms) {
    if (term->expressionType == ExpressionType::IS_NOT_NULL && term->getNumChildren() == 1 &&
        term->getChild(0)->expressionType == ExpressionType::PATTERN &&
        term->getChild(0)->getDataType().getLogicalTypeID() == LogicalTypeID::NODE) {
      if (counted) return std::nullopt;
      counted = term->getChild(0);
    } else predicates.push_back(term);
  }
  if (!counted || visible.contains(counted->getUniqueName()) || predicates.empty() ||
      !graph->containsQueryNode(counted->getUniqueName())) return std::nullopt;
  for (const auto& node : graph->getQueryNodes())
    if (node->getUniqueName() != counted->getUniqueName() && !visible.contains(node->getUniqueName())) return std::nullopt;
  // Avoid changing evaluation/error behavior of volatile or arbitrary scalar
  // expressions. The normal index matcher subsequently checks the exact
  // literal bound, labels, direction and predicate coverage.
  const auto constant = [](const std::shared_ptr<Expression>& e) {
    if (e->expressionType == ExpressionType::LITERAL) return true;
    return e->expressionType == ExpressionType::FUNCTION && e->getNumChildren() == 1 &&
        e->constCast<ScalarFunctionExpression>().getFunction().name == "TIMESTAMP" &&
        e->getChild(0)->expressionType == ExpressionType::LITERAL;
  };
  for (const auto& predicate : predicates) {
    if (!ExpressionTypeUtil::isComparison(predicate->expressionType) || predicate->getNumChildren() != 2) return std::nullopt;
    auto property = predicate->getChild(0), value = predicate->getChild(1);
    if (property->expressionType != ExpressionType::PROPERTY) std::swap(property, value);
    if (property->expressionType != ExpressionType::PROPERTY ||
        property->constCast<PropertyExpression>().getVariableName() != counted->getUniqueName() ||
        !constant(value)) return std::nullopt;
  }
  const auto retained = [&](const std::shared_ptr<Expression>& e) {
    // Group keys must be fixed for each incoming row, not re-evaluated
    // volatile calls whose values could change when optional rows disappear.
    if (e->expressionType != ExpressionType::PATTERN &&
        e->expressionType != ExpressionType::PROPERTY && !constant(e)) return false;
    for (const auto& name : collectDependentVarNames(e)) if (!visible.contains(name)) return false;
    return true;
  };
  if (body->getGroupByExpressions().empty()) return std::nullopt;
  for (const auto& e : body->getGroupByExpressions()) if (!retained(e)) return std::nullopt;
  for (const auto& e : body->getProjectionExpressions())
    if (e->getUniqueName() != aggregates[0]->getUniqueName() && !retained(e)) return std::nullopt;
  auto count = makeValueAggregateExpression(context, counted, aggregate.getAlias(),
      "COUNT(" + counted->constCast<NodeExpression>().getVariableName() + ")", counted->getRawNameVariables(), "COUNT");
  count->setUniqueName(aggregates[0]->getUniqueName());
  auto original = body->copy();
  auto staged = body->copy();
  auto projections = staged.getProjectionExpressions();
  for (auto& e : projections) if (e->getUniqueName() == aggregates[0]->getUniqueName()) e = count;
  staged.setProjectionExpressions(std::move(projections));
  staged.setAggregateExpressions({count});
  std::shared_ptr<Expression> predicate;
  for (const auto& term : predicates)
    predicate = binder->getExpressionBinder()->combineBooleanExpressions(ExpressionType::AND, predicate, term);
  match.setPredicate(std::move(predicate));
  part->setProjectionBody(std::move(staged));
  return ConditionalOptionalCountStage{std::move(original), &match};
}

void RewriterV4::visitRegularQueryUnsafe(BoundStatement& statement) {
  matchCatalogEntries_.reset();
  optionalPresenceSchemaSnapshot.reset();
  nodePresenceSetSourceProofs.clear();
  endpointSetSourceProofs.clear();
  pendingFillAnchorHints.clear();
  const auto& query = statement.cast<BoundRegularQuery>();
  // A CALL/UNION wrapper can feed rows into an apparently standalone branch.
  // Until that input is represented in the proof, do not treat it as closed.
  completeAggregateInputIsClosed = query.getPreQueryPart().empty() &&
                                  query.getPostSingleQuery() == nullptr;
  BoundStatementVisitor::visitRegularQueryUnsafe(statement);
  completeAggregateInputIsClosed = false;
}

void RewriterV4::enumerateGlobalCountPresenceVariants(NormalizedSingleQuery& query) {
  if (!globalCountProductProof || globalCountProductProof->factors.empty() ||
      query.getNumQueryParts() != 1 || binder == nullptr) return;
  auto* part = query.getQueryPartUnsafe(0);
  if (!part->hasProjectionBody() || part->hasProjectionBodyPredicate()) return;
  auto* body = part->getProjectionBodyUnsafe();
  if (body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit() ||
      !body->getGroupByExpressions().empty() || body->getProjectionExpressions().size() != 1 ||
      body->getAggregateExpressions().size() != 1) return;
  auto aggregate = body->getAggregateExpressions()[0];
  auto projection = body->getProjectionExpressions()[0];
  if (!aggregate || !projection || aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
      aggregate->getUniqueName() != globalCountProductProof->aggregateUniqueName ||
      aggregate->constCast<AggregateFunctionExpression>().getFunction().name != "SUM" ||
      aggregate->constCast<AggregateFunctionExpression>().isDistinct() || aggregate->getNumChildren() != 1 ||
      !matchesCountProduct(aggregate->getChild(0), globalCountProductProof->factors)) return;

  // The origin is COUNT(*), so even a completely empty carrier must produce
  // zero. Keep this output guard in every physical alternative, including the
  // original presence subset; do not trade correctness for its small cost.
  // Both references address the same aggregate accumulator. Aggregate bound
  // expressions deliberately have no generic copy(), unlike property leaves.
  if (projection->getUniqueName() != aggregate->getUniqueName()) {
    // A direct count already produced CASE WHEN sum IS NULL THEN 0 ELSE sum.
    // Its output remains valid when the same accumulator gains another factor.
    if (projection->expressionType != ExpressionType::CASE_ELSE) return;
    const auto& guard = projection->constCast<CaseExpression>();
    if (guard.getNumCaseAlternatives() != 1 ||
        guard.getElseExpression()->getUniqueName() != aggregate->getUniqueName()) return;
    const auto* arm = guard.getCaseAlternative(0);
    if (arm->whenExpression->expressionType != ExpressionType::IS_NULL ||
        arm->whenExpression->getNumChildren() != 1 ||
        arm->whenExpression->getChild(0)->getUniqueName() != aggregate->getUniqueName() ||
        arm->thenExpression->expressionType != ExpressionType::LITERAL ||
        arm->thenExpression->constCast<LiteralExpression>().getValue() != Value(int64_t{0})) return;
  }
  auto isNull = binder->getExpressionBinder()->bindNullOperatorExpression(
      ExpressionType::IS_NULL, expression_vector{aggregate});
  auto guarded = std::make_shared<CaseExpression>(aggregate->getDataType().copy(),
      aggregate, "idx_coalesce_zero(" + aggregate->getUniqueName() + ")");
  guarded->addCaseAlternative(std::move(isNull),
      std::make_shared<LiteralExpression>(Value(int64_t{0}), "0"));
  if (projection->getUniqueName() != aggregate->getUniqueName())
    guarded->setUniqueName(projection->getUniqueName());
  guarded->setParsedName(projection->getParsedName());
  guarded->setRawNameVariables(projection->getRawNameVariables());
  if (projection->hasAlias()) guarded->setAlias(projection->getAlias());
  // The output alias belongs to the CASE, not its child accumulator. Sharing
  // it would let GExprConverter resolve this new CASE as an already computed
  // child column by alias and silently bypass the null-to-zero expression.
  // Keep the aggregate unique identity, which both CASE references address.
  aggregate->setAlias("");
  body->setProjectionExpressions(expression_vector{std::move(guarded)});

  // Three factors can overflow an intermediate product before a later zero.
  // No presence-subset alternatives are admitted without that extra proof.
  if (globalCountProductProof->factors.size() > 2 || !binder->hasIndexRewriteReplay()) return;
  expression_vector factors;
  for (const auto& factor : globalCountProductProof->factors)
    if (std::none_of(factors.begin(), factors.end(), [&](const auto& existing) {
          return sameCountProperty(existing, factor);
        })) factors.push_back(factor);
  std::vector<BoundMatchClause*> matches, anchors(factors.size(), nullptr);
  for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
    auto* clause = part->getReadingClause(ci);
    if (clause->getClauseType() != ClauseType::MATCH) return;
    auto* match = &clause->cast<BoundMatchClause>();
    if (match->getMatchClauseType() != MatchClauseType::MATCH) return;
    matches.push_back(match);
    for (size_t i = 0; i < factors.size(); ++i) {
      const auto& owner = factors[i]->constCast<PropertyExpression>().getVariableName();
      const auto* collection = match->getQueryGraphCollection();
      for (uint32_t gi = 0; gi < collection->getNumQueryGraphs(); ++gi)
        if (collection->getQueryGraph(gi)->containsQueryNode(owner)) anchors[i] = match;
    }
  }
  if (std::any_of(anchors.begin(), anchors.end(), [](auto* anchor) { return anchor == nullptr; })) return;
  uint32_t existingMask = 0;
  std::function<void(const std::shared_ptr<Expression>&)> inspect = [&](const auto& predicate) {
    if (!predicate) return;
    if (globalCountProductProof->introducedPresencePredicates.contains(predicate->getUniqueName()) &&
        predicate->expressionType == ExpressionType::NOT_EQUALS && predicate->getNumChildren() == 2) {
      for (size_t i = 0; i < factors.size(); ++i)
        if (sameCountProperty(predicate->getChild(0), factors[i]) ||
            sameCountProperty(predicate->getChild(1), factors[i])) existingMask |= 1u << i;
    }
    if (predicate->expressionType == ExpressionType::AND)
      for (const auto& child : predicate->getChildren()) inspect(child);
  };
  for (const auto* match : matches) inspect(match->getPredicate());
  std::string identity = "global_count_presence/" + globalCountProductProof->aggregateUniqueName;
  for (const auto& factor : factors)
    identity += "/" + std::to_string(factor->getUniqueName().size()) + ":" + factor->getUniqueName();
  std::optional<uint32_t> selectedMask;
  for (uint32_t mask = 0; mask < (1u << factors.size()); ++mask) {
    if (mask == existingMask) continue;
    if (binder->acceptIndexRewriteChoice(identity + "/" + std::to_string(mask))) {
      selectedMask = mask;
      break;
    }
  }
  if (!selectedMask) return;
  std::function<std::shared_ptr<Expression>(const std::shared_ptr<Expression>&)> removeIntroduced =
      [&](const auto& predicate) -> std::shared_ptr<Expression> {
    if (!predicate || globalCountProductProof->introducedPresencePredicates.contains(predicate->getUniqueName()))
      return nullptr;
    if (predicate->expressionType != ExpressionType::AND) return predicate;
    std::shared_ptr<Expression> result;
    for (const auto& child : predicate->getChildren())
      result = binder->getExpressionBinder()->combineBooleanExpressions(
          ExpressionType::AND, result, removeIntroduced(child));
    return result;
  };
  for (auto* match : matches) match->setPredicate(removeIntroduced(match->getPredicate()));
  for (size_t i = 0; i < factors.size(); ++i) {
    if (!(*selectedMask & (1u << i))) continue;
    auto nonzero = binder->getExpressionBinder()->bindComparisonExpression(ExpressionType::NOT_EQUALS,
        expression_vector{deepCopyShared(factors[i]), std::make_shared<LiteralExpression>(Value(int64_t{0}), "0")});
    anchors[i]->setPredicate(binder->getExpressionBinder()->combineBooleanExpressions(
        ExpressionType::AND, anchors[i]->getPredicate(), std::move(nonzero)));
  }
}

void RewriterV4::applyPendingFillAnchorHints(NormalizedSingleQuery& query) {
  if (pendingFillAnchorHints.empty()) {
    return;
  }
  for (const auto& request : pendingFillAnchorHints) {
    if (request.anchor == nullptr || request.presencePredicate == nullptr) {
      continue;
    }
    const auto& anchorName = request.anchor->getUniqueName();
    const auto& predicateName = request.presencePredicate->getUniqueName();
    for (uint32_t pi = 0; pi < query.getNumQueryParts(); ++pi) {
      auto* part = query.getQueryPartUnsafe(pi);
      for (uint32_t ci = 0; ci < part->getNumReadingClause(); ++ci) {
        auto* clause = part->getReadingClause(ci);
        if (clause == nullptr || clause->getClauseType() != ClauseType::MATCH) {
          continue;
        }
        auto& match = clause->cast<BoundMatchClause>();
        if (match.getMatchClauseType() != MatchClauseType::MATCH ||
            match.hasHint()) {
          continue;
        }
        auto collection = match.getQueryGraphCollection();
        bool bindsAnchor = false;
        for (uint32_t gi = 0; gi < collection->getNumQueryGraphs(); ++gi) {
          bindsAnchor |=
              collection->getQueryGraph(gi)->containsQueryNode(anchorName);
        }
        if (!bindsAnchor) {
          continue;
        }
        // A later pass may have dropped the conjunct together with the
        // rewrite it guarded; only pin a clause that still filters the fill.
        bool keepsPresence = false;
        if (match.hasPredicate()) {
          for (const auto& conjunct : match.getPredicate()->splitOnAND()) {
            keepsPresence |= conjunct->getUniqueName() == predicateName;
          }
        }
        if (!keepsPresence) {
          continue;
        }
        auto hint = makeFillAnchorJoinHint(*collection, request.anchor);
        if (hint != nullptr) {
          match.setHint(std::move(hint));
          VLOG(1) << "Anchored FILL count rewrite at " << anchorName;
        }
      }
    }
  }
  pendingFillAnchorHints.clear();
}

// Only discard OPTIONAL witnesses whose sole contribution is SUM(0).
// The null-extended row retained for an empty match also contributes zero;
// duplicate prefix rows and matching edges therefore keep their exact sum.
static void restrictOptionalSumWitnesses(NormalizedSingleQuery& query, Binder& binder,
                                         main::ClientContext* context) {
  for (uint32_t pi = 1; pi < query.getNumQueryParts(); ++pi) {
    auto* part = query.getQueryPartUnsafe(pi);
    const auto* previous = query.getQueryPart(pi - 1);
    if (!previous->hasProjectionBody() || part->hasUpdatingClause() ||
        part->getNumReadingClause() != 1 || !part->hasProjectionBody()) continue;
    auto* clause = part->getReadingClause(0);
    if (clause->getClauseType() != ClauseType::MATCH) continue;
    auto& match = clause->cast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH ||
        match.hasPredicate() || match.hasHint()) continue;
    const auto* graphs = match.getQueryGraphCollection();
    if (graphs->getNumQueryGraphs() != 1 || graphs->getQueryNodes().size() != 2 ||
        graphs->getQueryRels().size() != 1 || graphs->getQueryRels()[0]->isRecursive()) continue;
    const auto* body = part->getProjectionBody();
    const auto aggregates = body->getAggregateExpressions();
    if (body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit() ||
        aggregates.size() != 1 || body->getGroupByExpressions().empty()) continue;
    const auto aggregate = aggregates[0];
    if (aggregate->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
    const auto& sum = aggregate->constCast<AggregateFunctionExpression>();
    if (sum.getFunction().name != "SUM" || sum.isDistinct() || sum.getNumChildren() != 1 ||
        sum.getChild(0)->expressionType != ExpressionType::CASE_ELSE) continue;
    const auto& value = sum.getChild(0)->constCast<CaseExpression>();
    if (value.getNumCaseAlternatives() != 1) continue;
    const auto integer = [](const std::shared_ptr<Expression>& e, int64_t expected) {
      return e && e->expressionType == ExpressionType::LITERAL &&
          e->getDataType().getLogicalTypeID() == LogicalTypeID::INT64 &&
          !e->constCast<LiteralExpression>().isNull() &&
          e->constCast<LiteralExpression>().getValue().getValue<int64_t>() == expected;
    };
    const auto* alternative = value.getCaseAlternative(0);
    if (!integer(alternative->thenExpression, 1) || !integer(value.getElseExpression(), 0)) continue;
    auto condition = alternative->whenExpression;
    // Boolean normalization may wrap a searched CASE condition in '= true'.
    if (condition->expressionType == ExpressionType::EQUALS && condition->getNumChildren() == 2) {
      auto literal = condition->getChild(1);
      if (literal->expressionType == ExpressionType::LITERAL &&
          literal->getDataType().getLogicalTypeID() == LogicalTypeID::BOOL &&
          !literal->constCast<LiteralExpression>().isNull() &&
          literal->constCast<LiteralExpression>().getValue().getValue<bool>())
        condition = condition->getChild(0);
    }
    if (condition->expressionType != ExpressionType::EQUALS || condition->getNumChildren() != 2 ||
        condition->getChild(0)->expressionType != ExpressionType::PROPERTY ||
        condition->getChild(1)->expressionType != ExpressionType::PROPERTY) continue;
    std::unordered_map<std::string, std::shared_ptr<NodeExpression>> prefix;
    for (const auto& e : previous->getProjectionBody()->getProjectionExpressions())
      if (ExpressionUtil::isNodePattern(*e))
        prefix.emplace(e->getUniqueName(), std::static_pointer_cast<NodeExpression>(e));
    std::shared_ptr<NodeExpression> member, anchor;
    for (const auto& node : graphs->getQueryNodes()) {
      if (prefix.contains(node->getUniqueName())) anchor = node;
      else member = node;
    }
    if (!member || !anchor || member->getNumEntries() != 1) continue;
    const auto& left = condition->getChild(0)->constCast<PropertyExpression>();
    const auto& right = condition->getChild(1)->constCast<PropertyExpression>();
    const auto* inner = &left;
    const auto* outer = &right;
    if (inner->getVariableName() != member->getUniqueName()) std::swap(inner, outer);
    const auto found = prefix.find(outer->getVariableName());
    if (inner->getVariableName() != member->getUniqueName() || found == prefix.end() ||
        found->second->getNumEntries() != 1 || found->first == anchor->getUniqueName() ||
        member->getTableIDs() != found->second->getTableIDs() ||
        !inner->isPrimaryKey() || !outer->isPrimaryKey() ||
        inner->getDataType() != outer->getDataType()) continue;
    bool closed = true;
    std::unordered_set<std::string> groups;
    for (const auto& e : body->getGroupByExpressions()) {
      closed &= ExpressionUtil::isNodePattern(*e) && prefix.contains(e->getUniqueName());
      groups.insert(e->getUniqueName());
    }
    for (const auto& e : body->getProjectionExpressions())
      closed &= e->getUniqueName() == aggregate->getUniqueName() || groups.contains(e->getUniqueName());
    // The post-aggregation predicate may read groups and this SUM only.
    std::function<bool(const std::shared_ptr<Expression>&)> outputOnly = [&](const auto& e) {
      if (!e || e->getUniqueName() == aggregate->getUniqueName()) return true;
      if (e->expressionType == ExpressionType::PROPERTY)
        return groups.contains(e->template constCast<PropertyExpression>().getVariableName());
      if (e->expressionType == ExpressionType::PATTERN) return groups.contains(e->getUniqueName());
      if (e->expressionType == ExpressionType::SUBQUERY || e->expressionType == ExpressionType::VARIABLE)
        return false;
      for (const auto& child : ExpressionChildrenCollector::collectChildren(*e))
        if (!outputOnly(child)) return false;
      return true;
    };
    if (!closed || !outputOnly(part->getProjectionBodyPredicate())) continue;
    // A surviving edge contributes one; the optional null edge contributes
    // zero. Count this nullable witness rather than reread the right join-key
    // vertex, which LEFT join lowering omits from its output aliases.
    std::shared_ptr<Expression> count = makeValueAggregateExpression(context,
        graphs->getQueryRels()[0], aggregate->getAlias(), aggregate->getParsedName(), {}, "COUNT");
    if (count->getDataType() != aggregate->getDataType()) continue;
    count->setUniqueName(aggregate->getUniqueName());
    auto reference = makeProjectionAliasReference(*count,
        aggregate->hasAlias() ? aggregate->getAlias() : aggregate->getUniqueName());
    // Preserve the aggregate identity across WITH boundaries and filters.
    for (uint32_t later = pi; later < query.getNumQueryParts(); ++later) {
      auto* next = query.getQueryPartUnsafe(later);
      const ExpressionRewriteRule substitute = [&](auto& e) {
        if (e->getUniqueName() != aggregate->getUniqueName()) return false;
        e = later == pi ? count : reference;
        return true;
      };
      const auto rewrite = [&](expression_vector expressions) {
        for (auto& e : expressions) rewriteExpressionTree(e, substitute);
        return expressions;
      };
      if (next->hasProjectionBody()) {
        auto* projection = next->getProjectionBodyUnsafe();
        projection->setProjectionExpressions(rewrite(projection->getProjectionExpressions()));
        projection->setGroupByExpressions(rewrite(projection->getGroupByExpressions()));
        projection->setAggregateExpressions(rewrite(projection->getAggregateExpressions()));
        projection->setOrderByExpressions(rewrite(projection->getOrderByExpressions()), projection->getSortingOrders());
      }
      auto predicate = next->getProjectionBodyPredicate();
      rewriteExpressionTree(predicate, substitute);
      next->setProjectionBodyPredicate(predicate);
      for (uint32_t ci = 0; ci < next->getNumReadingClause(); ++ci) {
        auto* reading = next->getReadingClause(ci);
        if (!reading->hasPredicate()) continue;
        auto predicate = reading->getPredicate();
        rewriteExpressionTree(predicate, substitute);
        reading->setPredicate(predicate);
      }
    }
    // Same-table primary keys identify exactly the same vertex.
    match.setPredicate(binder.getExpressionBinder()->bindComparisonExpression(
        ExpressionType::EQUALS,
        expression_vector{member->getInternalID(), found->second->getInternalID()}));
    LOG(INFO) << "Successfully restricted OPTIONAL SUM witnesses";
  }
}

// Whole-query rewrite strategies of visitSingleQueryUnsafe, in their order.
// The first group runs before relationship labels are resolved, the second
// after.
const RewriterV4::WholeQueryStrategy RewriterV4::kWholeQueryStrategies[] = {
    {"strategy.exists_entry_test", &RewriterV4::tryRewriteExistsEntryTest},
    {"strategy.distinct_presence_filter", &RewriterV4::tryRewriteDistinctPresenceFilter},
    {"strategy.excluded_endpoint_count", &RewriterV4::tryRewriteExcludedEndpointCount},
    {"strategy.carrier_pair_count", &RewriterV4::tryRewriteCarrierPairCount},
    {"strategy.fixed_anchor_pipeline", &RewriterV4::tryRewriteFixedAnchorPipeline},
    {"strategy.complete_aggregate", &RewriterV4::tryRewriteCompleteAggregate},
};
const RewriterV4::WholeQueryStrategy
    RewriterV4::kLabelAwareWholeQueryStrategies[] = {
        {"strategy.optional_count_presence",
         &RewriterV4::tryRewriteOptionalCountPresence},
};

// A merged PatternIR must not erase DISTINCT boundaries independently: match
// a complete DISTINCT/aggregate prefix of the query against NODE FILLs with a
// DISTINCT shape (runs after the whole-query strategies, before the
// per-part MATCH loop).
void RewriterV4::rewriteDistinctAggregatePrefix(NormalizedSingleQuery& query) {
  // A merged PatternIR must not erase DISTINCT boundaries independently.
  // Match a complete DISTINCT/aggregate prefix, including recursion bounds
  // and recursive predicates, and commit only after the normal projection
  // and predicate coverage checks accept its FILL replacement.
  RewriteStageTimer distinctPrefixTimer("strategy.distinct_aggregate_prefix");
  ScopedRouteInvocation routeInvocationScope;
  // The prefix must start with one MATCH and end in a later projection-only
  // aggregate. Check this once before enumerating catalog entries by length.
  if (query.getNumQueryParts() < 2 ||
      query.getQueryPart(0)->getNumReadingClause() != 1 ||
      query.getQueryPart(0)->getReadingClause(0)->getClauseType() != ClauseType::MATCH)
    return;
  bool hasAggregateEnd = false;
  for (uint32_t pi = 1; pi < query.getNumQueryParts(); ++pi) {
    const auto* part = query.getQueryPart(pi);
    if (part->hasProjectionBody() && !part->hasReadingClause() &&
        part->getProjectionBody()->hasAggregateExpressions()) {
      hasAggregateEnd = true;
      break;
    }
  }
  if (!hasAggregateEnd) return;
  auto distinctEntries = clientContext->getCatalog()->getExtendedIndexEntries(
      clientContext->getTransaction());
  filterAllowedRewriteTargets(distinctEntries);
  std::erase_if(distinctEntries, [&](const auto* entry) {
    return clientContext->getCatalog()->isExtendedIndexBuilding(entry->getName());
  });
  for (auto* entry : distinctEntries) {
    auto& info = entry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
    if (info.getFillType() != FillEntryType::NODE || !hasDistinctFillShape(info)) continue;
    for (uint32_t count = 2; count <= query.getNumQueryParts(); ++count) {
      const auto* last = query.getQueryPart(count - 1);
      if (!last->hasProjectionBody() || last->hasReadingClause() ||
          !last->getProjectionBody()->hasAggregateExpressions()) continue;
      QueryGraph graph;
      std::shared_ptr<Expression> predicate;
      bool eligible = true;
      for (uint32_t pi = 0; pi + 1 < count && eligible; ++pi) {
        const auto* part = query.getQueryPart(pi);
        if (part->getNumReadingClause() != 1 ||
            part->getReadingClause(0)->getClauseType() != ClauseType::MATCH) {
          eligible = false;
          break;
        }
        const auto* match = part->getReadingClause(0)->constPtrCast<BoundMatchClause>();
        const auto* collection = match->getQueryGraphCollection();
        for (uint32_t gi = 0; gi < collection->getNumQueryGraphs(); ++gi) {
          const auto* source = collection->getQueryGraph(gi);
          for (const auto& node : source->getQueryNodes()) {
            if (!graph.containsQueryNode(node->getUniqueName())) graph.addQueryNode(node);
          }
          for (const auto& rel : source->getQueryRels()) {
            if (!graph.containsQueryRel(rel->getUniqueName())) graph.addQueryRel(rel);
          }
        }
        if (match->hasPredicate()) {
          predicate = binder->getExpressionBinder()->combineBooleanExpressions(
              ExpressionType::AND, predicate, deepCopyShared(match->getPredicate()));
        }
      }
      if (!eligible) continue;
      auto nodesIR = convertGraphPatternToIR(graph);
      auto indexIR = info.getPatternIR();
      if (nodesIR.nodesInfo.size() != indexIR.nodesInfo.size() ||
          nodesIR.relsInfo.size() != indexIR.relsInfo.size()) continue;
      auto [matched, start] = PatternIR::findMatch(nodesIR, indexIR, entry->getName());
      (void)start;
      if (!matched) continue;
      auto shape = distinctFillShape(query, count, nodesIR, true);
      if (!shape.has_value() || std::find(info.getPredicateTemplates().begin(),
          info.getPredicateTemplates().end(), *shape) == info.getPredicateTemplates().end()) continue;
      QueryGraphCollection collection;
      collection.addAndMergeQueryGraphIfConnected(std::move(graph));
      auto match = std::make_unique<BoundMatchClause>(std::move(collection), MatchClauseType::MATCH);
      match->setPredicate(std::move(predicate));
      auto* matchPtr = match.get();
      NormalizedQueryPart stagedPart;
      stagedPart.addReadingClause(std::move(match));
      stagedPart.setProjectionBody(last->getProjectionBody()->copy());
      NormalizedSingleQuery stagedQuery;
      stagedQuery.appendQueryPart(std::move(stagedPart));
      auto* part = stagedQuery.getQueryPartUnsafe(0);
      currentQuery_ = &stagedQuery;
      mergedQueryIR_ = nodesIR;
      additionalFillTables.clear();
      propertyRewriteTargets.clear();
      expressionsToRewrite.clear();
      auto candidate = makeRewriteCandidate(*matchPtr, nodesIR, entry, indexIR);
      if (!candidate.has_value() || !validateRewriteCandidate(*matchPtr, *part, nodesIR, *candidate)) {
        currentQuery_ = nullptr;
        continue;
      }
      std::string prefixChoice = "distinct-prefix:" + entry->getName();
      for (const auto& node : nodesIR.nodesInfo) prefixChoice += ":" + node.uniqName;
      for (const auto& rel : nodesIR.relsInfo) prefixChoice += ":" + rel.uniqName;
      if (!acceptRouteChoice(*binder, "strategy.distinct_aggregate_prefix", prefixChoice)) {
        currentQuery_ = nullptr;
        continue;
      }
      if (!rewriteMatchClause(*matchPtr, *part, nodesIR, *candidate)) {
        currentQuery_ = nullptr;
        continue;
      }
      for (uint32_t pi = count; pi < query.getNumQueryParts(); ++pi)
        rewriteReferencesFromPreviousQueryPart(*query.getQueryPartUnsafe(pi));
      uniqueNameRewriteMap.clear();
      for (uint32_t pi = 0; pi < count; ++pi) query.removeQueryPart(0);
      query.insertQueryPart(0, std::move(*part));
      currentQuery_ = nullptr;
      ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied DISTINCT aggregate index rewrite with index: " << entry->getName();
      break;
    }
  }
}

// Longest order (rewrite_order.h, paper Algorithm 1): rewrite stage `stage`
// until no route applies. Each round tries the index path lengths from the
// longest down; for one length it tries the routes in table order: the
// pre-passes; in the first stage only, the weighted aggregates, the
// whole-query strategies and the DISTINCT aggregate prefix (routes that fold
// from the first stage on); then the per-MATCH candidates of this stage. The
// first route that commits ends the round. Returns what tryRewriteQueryPart
// returns: whether the per-MATCH rewrites left the stage without reading
// clauses.
bool RewriterV4::rewriteStageLongestFirst(NormalizedSingleQuery& query,
                                          uint32_t stage, bool firstStage) {
  RewriteStageTimer stageTimer("v4.longest_stage");
  const auto entries = clientContext->getCatalog()->getExtendedIndexEntries(
      clientContext->getTransaction());
  std::set<size_t, std::greater<>> lengths;
  for (const auto* entry : entries) {
    if (const auto* info =
            dynamic_cast<const catalog::FillIndexAuxInfo*>(&entry->getAuxInfo()))
      lengths.insert(fillIndexPathLength(*info));
  }
  const bool checkDecline =
      neug::fill::env(neug::fill::TestHook::CheckRewriteDecline) != nullptr &&
      statement_ != nullptr;
  // The per-MATCH pass prunes the labels of each connected MATCH graph (an
  // equivalence, not a rewrite). The legacy order always applies it; here it
  // runs once up front, since that route may be skipped (see below).
  const auto pruneStageLabels = [&] {
    if (stage >= query.getNumQueryParts()) return;
    auto* part = query.getQueryPartUnsafe(stage);
    for (uint32_t c = 0; c < part->getNumReadingClause(); ++c) {
      auto* clause = part->getReadingClause(c);
      if (clause->getClauseType() != ClauseType::MATCH) continue;
      auto* graphs = clause->cast<BoundMatchClause>().getQueryGraphCollectionUnsafe();
      if (graphs->getNumQueryGraphs() != 1) continue;
      QueryGraphLabelAnalyzer analyzer(*clientContext, false /* throwOnViolate */);
      analyzer.pruneLabel(*graphs->getQueryGraphUnsafe(0));
    }
  };
  pruneStageLabels();
  mergedRevision_.reset();
  // Lengths at which some index could embed in a MATCH of this stage: the
  // structural precheck the per-MATCH loop applies to each candidate (edge
  // and node labels present), relaxed to label subsets so that it also
  // covers multi-label groups (a union-label node or edge of the query), and
  // all lengths for the paths that bypass it (disconnected MATCH, recursive
  // edges).
  // Also tells whether the per-MATCH route may take every length in one call:
  // not for union-label nodes or edges (a multi-label group is tried before
  // the single candidates, whatever their length), nor for a disconnected
  // MATCH (independent node presence).
  bool perMatchBatchable = true;
  const auto perMatchLengths = [&] {
    std::set<size_t> result;
    perMatchBatchable = true;
    if (stage >= query.getNumQueryParts()) return result;
    const auto* part = query.getQueryPart(stage);
    std::vector<PatternIR> graphs;
    for (uint32_t c = 0; c < part->getNumReadingClause(); ++c) {
      const auto* clause = part->getReadingClause(c);
      if (clause->getClauseType() != ClauseType::MATCH) continue;
      const auto* collection = clause->constCast<BoundMatchClause>().getQueryGraphCollection();
      if (collection->getNumQueryGraphs() != 1) {
        perMatchBatchable = false;
        return std::set<size_t>(lengths.begin(), lengths.end());
      }
      graphs.push_back(convertGraphPatternToIR(*collection->getQueryGraph(0)));
      for (const auto& node : graphs.back().nodesInfo)
        perMatchBatchable &= node.nodeLabels.size() <= 1;
      for (const auto& rel : graphs.back().relsInfo)
        perMatchBatchable &= rel.relLabels.size() <= 1;
      // Weighted recursive coverage bypasses the precheck below.
      for (const auto& rel : graphs.back().relsInfo)
        if (rel.relType != QueryRelType::NON_RECURSIVE) return std::set<size_t>(lengths.begin(), lengths.end());
    }
    for (const auto* entry : entries) {
      const auto* info = dynamic_cast<const catalog::FillIndexAuxInfo*>(&entry->getAuxInfo());
      if (info == nullptr) continue;
      const auto& index = info->getPatternIR();
      const auto length = fillIndexPathLength(*info);
      if (result.contains(length)) continue;
      const bool recursive = std::any_of(index.relsInfo.begin(), index.relsInfo.end(),
          [](const auto& rel) { return rel.relType != QueryRelType::NON_RECURSIVE; });
      const auto allowedMissing = info->getFillType() == FillEntryType::REL ? 1 : 0;
      const auto subset = [](const auto& indexLabels, const auto& queryLabels) {
        return std::all_of(indexLabels.begin(), indexLabels.end(), [&](auto label) {
          return std::find(queryLabels.begin(), queryLabels.end(), label) != queryLabels.end();
        });
      };
      for (const auto& graph : graphs) {
        const auto missing = std::count_if(index.relsInfo.begin(), index.relsInfo.end(),
            [&](const auto& indexRel) {
              return std::none_of(graph.relsInfo.begin(), graph.relsInfo.end(), [&](const auto& rel) {
                return rel.relType == indexRel.relType &&
                    (rel.edgeType == indexRel.edgeType ||
                     (rel.edgeType == EdgeType::UNDIRECTED && indexRel.edgeType == EdgeType::OUTGOING)) &&
                    subset(indexRel.relLabels, rel.relLabels);
              });
            });
        const bool nodesPresent = std::all_of(index.nodesInfo.begin(), index.nodesInfo.end(),
            [&](const auto& indexNode) {
              return std::any_of(graph.nodesInfo.begin(), graph.nodesInfo.end(), [&](const auto& node) {
                return subset(indexNode.nodeLabels, node.nodeLabels);
              });
            });
        if (recursive || (missing <= allowedMissing && nodesPresent)) {
          result.insert(length);
          break;
        }
      }
    }
    return result;
  };
  // One route attempt; true if it committed a rewrite. A route that declines
  // must leave the statement unchanged (checked under the test hook).
  const auto attempt = [&](const char* route, const std::function<void()>& run,
                           const std::function<void()>& normalize = {}) {
    // A route's own normalization (not a rewrite) runs before the snapshot.
    if (checkDecline && normalize) normalize();
    const auto before = ::neug::binder::committedIndexRewrites;
    std::string snapshot;
    if (checkDecline) snapshot = structuredBoundStatementJson(*statement_, *clientContext);
    run();
    if (::neug::binder::committedIndexRewrites != before) {
      VLOG(1) << "FILL_ROUTE_COMMIT route=" << route << " length="
              << (routeAdmission.lengths.empty() ? 0 : *routeAdmission.lengths.rbegin())
              << (routeAdmission.lengths.size() > 1 ? "+" : "") << " stage=" << stage;
      return true;
    }
    if (checkDecline &&
        snapshot != structuredBoundStatementJson(*statement_, *clientContext)) {
      LOG(ERROR) << "FILL_ROUTE_DECLINE_CHANGED route=" << route << " stage=" << stage;
      throw std::runtime_error(
          std::string("FILL rewrite route declined but changed the statement: ") + route);
    }
    return false;
  };
  bool conditionalCommitted = false;
  bool projectionOnly = false;
  // The whole-query routes read the query as the legacy order hands it to
  // them: before any per-MATCH rewrite. Once a per-MATCH rewrite committed,
  // they are no longer offered (they would see a query they were not
  // written for).
  bool matchRewriteCommitted = false;
  const auto maxRounds = mergedQueryIR_.relsInfo.size() + entries.size() + 1;
  // The per-MATCH attempt at one admission (one length, or every length).
  const auto tryPerMatch = [&]() {
    auto* part = query.getQueryPartUnsafe(stage);
    decltype(stageConditionalOptionalCount(query, stage, binder, clientContext)) conditional;
    if (!conditionalCommitted)
      conditional = stageConditionalOptionalCount(query, stage, binder, clientContext);
    const auto beforeMatch = committedMatchRewrites;
    const bool committed = attempt(
        "v4.query_part", [&] { projectionOnly |= tryRewriteQueryPart(*part); },
        pruneStageLabels);
    if (conditional) {
      if (committedMatchRewrites == beforeMatch) {
        conditional->match->setPredicate(nullptr);
        part->setProjectionBody(std::move(conditional->originalBody));
      } else {
        conditionalCommitted = true;
        LOG(INFO) << "Committed conditional optional count through matching FILL index";
      }
    }
    matchRewriteCommitted |= committed;
    return committed;
  };
  for (size_t round = 0; round < maxRounds && stage < query.getNumQueryParts(); ++round) {
    bool committed = false;
    const auto matchLengths = perMatchLengths();
    const bool wholeQueryOffered = firstStage && !matchRewriteCommitted;
    // A declining route preserves the query. Check for weighted relationships
    // once this round before fetching the catalog for each candidate length.
    bool offerWeights = false;
    if (wholeQueryOffered) {
      for (size_t pi = 0; pi < query.getNumQueryParts() && !offerWeights; ++pi) {
        const auto* part = query.getQueryPart(pi);
        for (size_t ci = 0; ci < part->getNumReadingClause() && !offerWeights; ++ci) {
          const auto* clause = part->getReadingClause(ci);
          if (clause->getClauseType() != ClauseType::MATCH) continue;
          const auto* graphs = clause->constCast<BoundMatchClause>().getQueryGraphCollection();
          for (size_t gi = 0; gi < graphs->getNumQueryGraphs() && !offerWeights; ++gi) {
            const auto* graph = graphs->getQueryGraph(gi);
            for (size_t ri = 0; ri < graph->getNumQueryRels() && !offerWeights; ++ri)
              offerWeights = QueryRelTypeUtils::isWeighted(graph->getQueryRel(ri)->getRelType());
          }
        }
      }
    }
    // Lengths at which a route other than the per-MATCH one competes. Between
    // them, the per-MATCH route takes a run of lengths in one call: it tries
    // its candidates longest first (unless perMatchBatchable is false).
    std::set<size_t> competing;
    if (wholeQueryOffered) competing.insert(lengths.begin(), lengths.end());
    for (const auto& route : prePassRoutes_)
      competing.insert(route.route.lengths.begin(), route.route.lengths.end());
    std::set<size_t> batch;
    const auto flushBatch = [&] {
      std::set<size_t> admitted;
      for (const auto length : batch)
        if (matchLengths.contains(length)) admitted.insert(length);
      batch.clear();
      if (admitted.empty() || query.getQueryPart(stage)->getNumReadingClause() == 0) return false;
      ScopedRouteAdmission admission(std::move(admitted), stage, query);
      return tryPerMatch();
    };
    for (const auto length : lengths) {
      if (!competing.contains(length) && perMatchBatchable) {
        batch.insert(length);
        continue;
      }
      if ((committed = flushBatch())) break;
      ScopedRouteAdmission admission({length}, stage, query);
      for (const auto& route : prePassRoutes_) {
        if (!route.route.lengths.contains(length)) continue;
        committed = attempt(route.stage, [&] {
          RewriteStageTimer timer(route.stage);
          route.route.apply(query);
        });
        if (committed) break;
      }
      if (!committed && wholeQueryOffered) {
        // As in the legacy order, these routes see no current query.
        auto* current = currentQuery_;
        currentQuery_ = nullptr;
        if (offerWeights) {
          committed = attempt("strategy.weighted_aggregates", [&] {
            RewriteStageTimer timer("strategy.weighted_aggregates");
            auto weightEntries = entries;
            filterAllowedRewriteTargets(weightEntries);
            committedMatchRewrites += rewriteWeightedPatternAggregates(
                query, *binder, *clientContext, weightEntries);
          });
        }
        const auto tryStrategies = [&](const auto& strategies) {
          for (const auto& strategy : strategies) {
            if (committed) return;
            committed = attempt(strategy.name, [&] {
              timeRewriteStage(strategy.name, [&] { return (this->*strategy.apply)(query); });
            });
          }
        };
        if (!committed) {
          tryStrategies(kWholeQueryStrategies);
          tryStrategies(kLabelAwareWholeQueryStrategies);
          if (!committed) {
            committed = attempt("strategy.distinct_aggregate_prefix",
                                [&] { rewriteDistinctAggregatePrefix(query); });
          }
        }
        currentQuery_ = current;
        if (committed) {
          mergedQueryIR_ = buildMergedQueryIR(query);
          mergedRevision_ = ::neug::binder::committedIndexRewrites;
        }
      }
      if (!committed && matchLengths.contains(length) && stage < query.getNumQueryParts() &&
          query.getQueryPart(stage)->getNumReadingClause() != 0) {
        committed = tryPerMatch();
      }
      if (committed) break;
    }
    if (!committed) committed = flushBatch();
    if (!committed || pendingPreQueryPart.has_value()) break;
  }
  return projectionOnly && stage < query.getNumQueryParts() &&
         query.getQueryPart(stage)->getNumReadingClause() == 0;
}

void RewriterV4::visitSingleQueryUnsafe(NormalizedSingleQuery& query) {
  RewriteStageTimer singleQueryTimer("v4.single_query");
  committedMatchRewrites = 0;
  globalCountProductProof.reset();
  aggregateGroups.clear();
  relLabels.clear();
  if (binder == nullptr) {
    return;
  }
  if (!binder->allowIndexRewrite()) {
    return;
  }
  if (clientContext->getCatalog()
          ->getExtendedIndexEntries(clientContext->getTransaction())
          .empty()) {
    return;
  }
  for (auto i = 0u; i < query.getNumQueryParts(); i++) {
    if (query.getQueryPartUnsafe(i)->hasUpdatingClause()) {
      tryRewriteIndexedAggregateSet(query);
      return;
    }
  }

  if (!binder->hasIndexRewriteReplay()) restrictOptionalSumWitnesses(query, *binder, clientContext);

  if (completeAggregateInputIsClosed && query.getNumQueryParts() == 1) {
    const auto* part = query.getQueryPart(0);
    const auto* body = part->hasProjectionBody() ? part->getProjectionBody() : nullptr;
    bool eligible = body && !part->hasProjectionBodyPredicate() && !body->isDistinct() &&
        !body->hasOrderByExpressions() && !body->hasSkipOrLimit() &&
        body->getGroupByExpressions().empty() && body->getProjectionExpressions().size() == 1 &&
        body->getAggregateExpressions().size() == 1;
    for (uint32_t ci = 0; eligible && ci < part->getNumReadingClause(); ++ci) {
      const auto* clause = part->getReadingClause(ci);
      eligible = clause->getClauseType() == ClauseType::MATCH &&
          clause->constCast<BoundMatchClause>().getMatchClauseType() == MatchClauseType::MATCH &&
          !clause->constCast<BoundMatchClause>().hasPredicate();
    }
    if (eligible) {
      const auto aggregate = body->getAggregateExpressions()[0];
      const auto projection = body->getProjectionExpressions()[0];
      if (aggregate && projection && aggregate->expressionType == ExpressionType::AGGREGATE_FUNCTION &&
          aggregate->constCast<AggregateFunctionExpression>().getFunction().name == "COUNT_STAR" &&
          !aggregate->constCast<AggregateFunctionExpression>().isDistinct() &&
          aggregate->getUniqueName() == projection->getUniqueName())
        globalCountProductProof = GlobalCountProductProof{aggregate->getUniqueName(), {}, {}};
    }
  }

  if (!longestOrder_) {
    RewriteStageTimer weightedTimer("strategy.weighted_aggregates");
    auto weightEntries = clientContext->getCatalog()->getExtendedIndexEntries(
        clientContext->getTransaction());
    filterAllowedRewriteTargets(weightEntries);
    committedMatchRewrites += rewriteWeightedPatternAggregates(
        query, *binder, *clientContext, weightEntries);
  }
  // Whole-query strategies, in this order; the first that commits a rewrite
  // ends the visit of this query. (Longest order: routes of the first stage.)
  for (const auto& strategy : kWholeQueryStrategies) {
    if (longestOrder_) break;
    if (timeRewriteStage(strategy.name, [&] { return (this->*strategy.apply)(query); })) return;
  }

  // Resolve physical relationship labels once within the timed visit.
  for (auto* group : clientContext->getCatalog()->getRelGroupEntries(
           clientContext->getTransaction())) {
    for (const auto tableID : group->getRelTableIDs()) {
      relLabels.emplace(tableID, group->getName());
    }
  }

  for (const auto& strategy : kLabelAwareWholeQueryStrategies) {
    if (longestOrder_) break;
    if (timeRewriteStage(strategy.name, [&] { return (this->*strategy.apply)(query); })) return;
  }

  if (!longestOrder_) rewriteDistinctAggregatePrefix(query);

  currentQuery_ = &query;
  mergedRevision_.reset();
  mergedQueryIR_ = timeRewriteStage("v4.merged_ir", [&] { return buildMergedQueryIR(query); });

  RewriteStageTimer partLoopTimer("v4.query_part_loop");
  bool collapseNextProjectionPart = false;
  bool firstLongestStage = true;
  for (auto i = 0u; i < query.getNumQueryParts();) {
    auto queryPart = query.getQueryPartUnsafe(i);
    if (collapseNextProjectionPart) {
      collapseNextProjectionPart = false;
      // References in a projection-only part still point at the aggregate
      // expressions produced by the preceding reading part. Rewrite them
      // before collapsing the two parts; otherwise the collapse removes the
      // boundary that makes those aliases resolvable and leaves stale
      // variables nested in expressions such as CASE.
      rewriteReferencesFromPreviousQueryPart(*queryPart);
      uniqueNameRewriteMap.clear();
      if (i > 0 && collapseAggregateRollupIntoReadingPart(
                       clientContext, *query.getQueryPartUnsafe(i - 1),
                       *queryPart)) {
        query.removeQueryPart(i);
        deferredPropertyRewriteMap.clear();
        continue;
      }
    }
    rewriteReferencesFromPreviousQueryPart(*queryPart);
    uniqueNameRewriteMap.clear();
    applyDeferredRebindPredicates(*queryPart);
    if (query.getQueryPart(i)->getNumReadingClause() == 0) {
      ++i;
      continue;
    }
    decltype(stageConditionalOptionalCount(query, i, binder, clientContext)) conditionalCount;
    if (!longestOrder_)
      conditionalCount = stageConditionalOptionalCount(query, i, binder, clientContext);
    const auto beforeConditionalRewrite = committedMatchRewrites;
    const auto rewriteCreatedProjectionOnlyPart = longestOrder_
        ? rewriteStageLongestFirst(query, i, std::exchange(firstLongestStage, false))
        : tryRewriteQueryPart(*queryPart);
    // A route of the longest order can replace or insert query parts.
    if (longestOrder_) queryPart = query.getQueryPartUnsafe(i);
    if (conditionalCount) {
      if (committedMatchRewrites == beforeConditionalRewrite) {
        conditionalCount->match->setPredicate(nullptr);
        queryPart->setProjectionBody(std::move(conditionalCount->originalBody));
      } else {
        LOG(INFO) << "Committed conditional optional count through matching FILL index";
      }
    }
    const auto insertedPreQueryPart = pendingPreQueryPart.has_value();
    if (insertedPreQueryPart) {
      query.insertQueryPart(i, std::move(*pendingPreQueryPart));
      pendingPreQueryPart.reset();
      ++i;
    }
    if (!insertedPreQueryPart && rewriteCreatedProjectionOnlyPart && i > 0) {
      removeSingletonFillSums(*query.getQueryPartUnsafe(i - 1),
                              *query.getQueryPartUnsafe(i));
    }
    if (!insertedPreQueryPart && rewriteCreatedProjectionOnlyPart && i > 0 &&
        mergeRewriteCreatedAggregatePart(
            *query.getQueryPartUnsafe(i - 1),
            *query.getQueryPartUnsafe(i))) {
      const auto previousHasPredicate =
          query.getQueryPartUnsafe(i - 1)->hasProjectionBodyPredicate();
      query.removeQueryPart(i);
      collapseNextProjectionPart = !previousHasPredicate;
      continue;
    }
    ++i;
  }
  partLoopTimer.stop();
  RewriteStageTimer cleanupTimer("v4.cleanup");
  // Cleanup is conditional on an actual committed substitution in this
  // branch, including specialized passes which precede V4. Merely inspecting
  // an unrelated READY index must preserve the original graph and join-order
  // ties; otherwise an index that is never read receives fictitious savings.
  // Test hook (audit A4 regression): fail after this query was modified.
  if (committedMatchRewrites != 0 &&
      neug::fill::env(neug::fill::TestHook::FailIndexRewrite) != nullptr) {
    throw std::runtime_error(
        "injected index rewrite failure (NEUG_TEST_FAIL_INDEX_REWRITE)");
  }
  if (committedMatchRewrites != 0 || binder->hasIndexRewriteApplied(query)) {
    stripPinnedFillGuards(query);
    // Run after both FILL substitutions so the existing following-aggregate
    // proof can first remove the second grouping.
    if (query.getNumQueryParts() > 0) {
      if (removeFirstUniqueScanFillSums(*query.getQueryPartUnsafe(0))) {
        inlineUniqueScanFillProjections(query);
      } else {
        removeFirstUniquePairEdgeFillSums(*query.getQueryPartUnsafe(0), clientContext);
      }
    }
    removeLinearConditionalFillRollup(query);
    removeBoundSingletonFillSums(query);
    restoreConnectedQueryGraphs(query);
    if (completeAggregateInputIsClosed)
      removeSchemaProvenLeadingDistinct(query);
  }
  enumerateGlobalCountPresenceVariants(query);
  applyPendingFillAnchorHints(query);
  currentQuery_ = nullptr;
}

}  // namespace binder
}  // namespace neug
