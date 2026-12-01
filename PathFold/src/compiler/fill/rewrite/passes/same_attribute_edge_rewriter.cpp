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
#include "neug/compiler/binder/rewriter/rewrite_events.h"
#include "neug/compiler/binder/rewriter/rewrite_order.h"
#include "neug/compiler/binder/rewriter/complete_key_group_rewriter.h"
#include "neug/compiler/binder/rewriter/same_attribute_edge_rewriter.h"

#include <algorithm>
#include <cstdlib>
#include <functional>
#include <optional>
#include <set>
#include <sstream>
#include <unordered_map>
#include <unordered_set>

#include "glog/logging.h"
#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/expression/aggregate_function_expression.h"
#include "neug/compiler/binder/expression/case_expression.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/node_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/expression/rel_expression.h"
#include "neug/compiler/binder/expression_visitor.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/binder/query/reading_clause/bound_unwind_clause.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/function_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/node_table_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/common/constants.h"
#include "neug/compiler/function/built_in_function_utils.h"
#include "neug/compiler/function/gds/rec_joins.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/parser/parser.h"
#include "neug/fill/config.h"
#include "neug/fill/schema_facts.h"

// Same-attribute edge subset (e.g. BI11 same-country KNOWS).
//
// A REL FILL of the form
//   MATCH (a)-[:R1]->(x)-[:R2]->(ca), (b)-[:R1]->(y)-[:R2]->(cb), (a)-[k:E]->(b)
//   WHERE ca.P = cb.P
//   RETURN a.<pk>, b.<pk>, k.p1, ...
// stores one edge for every E edge (and every witness pair of attribute paths)
// whose endpoints reach attribute nodes with equal P. It is a subset of E that
// copies the properties of the E edge it came from.
//
// A query edge q:E between u and v may read that subset instead of E when the
// query itself proves the subset condition for every row q is used in: u and v
// are each constrained by the same attribute path to a node whose P equals the
// same literal or parameter, in mandatory MATCH clauses. Every original clause
// and predicate is kept, so the only change is that q no longer enumerates E
// edges whose rows a retained constraint removes anyway. Three conditions make
// that removal invisible:
//  * q's own query part ends in a DISTINCT projection without aggregates and
//    does not project q, so neither the dropped rows nor the duplicate subset
//    edges (one per witness pair) reach any output;
//  * a constraint in a later part is reached only through projections without
//    aggregates, SKIP or LIMIT, which commute with a filter on a carried node;
//  * q is read only through properties the subset copies from E.
// The literal must be equal on both sides; NULL never satisfies equality, so a
// NULL literal yields no rows either way.


namespace neug::binder {
namespace {
// FILL source statements bound during one top-level rewrite, shared by the
// subset, path and partition proofs (each only reads them).
thread_local std::unordered_map<const catalog::FillIndexAuxInfo*, std::shared_ptr<BoundStatement>> boundFillSources;

}  // namespace
std::shared_ptr<BoundStatement> boundFillSource(const catalog::FillIndexAuxInfo& info,
                                                main::ClientContext& context) {
  auto found = boundFillSources.find(&info);
  if (found != boundFillSources.end()) return found->second;
  std::shared_ptr<BoundStatement> bound;
  // Parsing depends only on the source text. Binding still runs against the
  // current transaction, so schema changes cannot reuse a stale proof.
  static thread_local std::unordered_map<std::string,
      std::shared_ptr<const parser::Statement>> parsedSources;
  const auto& sourceQuery = info.getSourceQuery();
  auto parsed = parsedSources.find(sourceQuery);
  if (parsed == parsedSources.end()) {
    auto statements = parser::Parser::parseQuery(sourceQuery);
    std::shared_ptr<const parser::Statement> statement;
    if (statements.size() == 1 &&
        statements[0]->getStatementType() == common::StatementType::QUERY) {
      statement = std::move(statements[0]);
    }
    if (parsedSources.size() >= 64) parsedSources.clear();
    parsed = parsedSources.emplace(sourceQuery, std::move(statement)).first;
  }
  if (parsed->second) {
    Binder sourceBinder(&context);
    sourceBinder.setAllowIndexRewrite(false);
    bound = sourceBinder.bind(*parsed->second);
  }
  boundFillSources.emplace(&info, bound);
  return bound;
}
void resetBoundFillSources() { boundFillSources.clear(); }
}  // namespace neug::binder

namespace neug::binder {
namespace {
#define SUBSET_DECLINE                                                   \
  do {                                                                 \
    VLOG(2) << "Same-attribute edge index declined at " << __LINE__; \
    return std::nullopt;                                               \
  } while (0)
using namespace common;
using namespace catalog;
using Expr = std::shared_ptr<Expression>;

struct Step {
  std::set<table_id_t> relTables;
  bool forward;  // walk from the rel's source to its destination
  std::set<table_id_t> nextTables;
};

struct SubsetIndex {
  std::string name;
  std::string carrier;  // REL table holding the subset
  std::set<table_id_t> edgeTables;
  std::vector<Step> path;
  std::string attribute;
  std::vector<std::string> copied;  // E properties stored on the subset edge
};

std::set<table_id_t> tablesOf(const NodeOrRelExpression& e) {
  const auto ids = e.getTableIDs();
  return {ids.begin(), ids.end()};
}

bool allowed(const std::string& table) {
  const auto* value =
      neug::fill::env(neug::fill::Flag::IndexRewriteAllowTargets);
  if (value == nullptr || *value == '\0') return true;
  std::istringstream input(value);
  for (std::string token; std::getline(input, token, ',');) {
    const auto first = token.find_first_not_of(" \t\r\n");
    if (first == std::string::npos) continue;
    token = token.substr(first, token.find_last_not_of(" \t\r\n") - first + 1);
    if (token == table) return true;
  }
  return false;
}

std::vector<std::shared_ptr<RelExpression>> allRels(const BoundMatchClause& match) {
  std::vector<std::shared_ptr<RelExpression>> rels;
  const auto* graphs = match.getQueryGraphCollection();
  for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g)
    for (const auto& rel : graphs->getQueryGraph(g)->getQueryRels()) rels.push_back(rel);
  return rels;
}

// Walk the unique simple chain from `start` to the node named `end`, using
// every rel in `rels` except `skip` at most once.
std::optional<std::vector<Step>> chain(const std::shared_ptr<NodeExpression>& start,
                                       const std::string& end,
                                       const std::vector<std::shared_ptr<RelExpression>>& rels,
                                       std::unordered_set<std::string>& used) {
  std::vector<Step> steps;
  auto current = start;
  while (current->getUniqueName() != end) {
    std::shared_ptr<RelExpression> next;
    for (const auto& rel : rels) {
      if (used.contains(rel->getUniqueName())) continue;
      if (rel->getSrcNode()->getUniqueName() == current->getUniqueName() ||
          rel->getDstNode()->getUniqueName() == current->getUniqueName()) {
        if (next != nullptr) return std::nullopt;  // branching
        next = rel;
      }
    }
    if (next == nullptr || next->isRecursive() ||
        next->getDirectionType() != RelDirectionType::SINGLE) return std::nullopt;
    used.insert(next->getUniqueName());
    const bool forward = next->getSrcNode()->getUniqueName() == current->getUniqueName();
    current = forward ? next->getDstNode() : next->getSrcNode();
    steps.push_back({tablesOf(*next), forward, tablesOf(*current)});
    if (steps.size() > 8) return std::nullopt;
  }
  return steps;
}

std::optional<SubsetIndex> proveIndex(const IndexCatalogEntry& entry, const FillIndexAuxInfo& info,
                                      main::ClientContext& context) {
  if (info.getFillType() != FillEntryType::REL) SUBSET_DECLINE;
  if (info.isVariadicRelIndex()) SUBSET_DECLINE;
  if (!info.isRewriteReady()) SUBSET_DECLINE;
  if (info.getSourceQuery().empty()) SUBSET_DECLINE;
  if (!allowed(info.getTableName())) SUBSET_DECLINE;
  auto* carrier = context.getCatalog()->getTableCatalogEntry(
      context.getTransaction(), info.getTableName(), context.useInternalCatalogEntry());
  if (carrier == nullptr || carrier->getType() != CatalogEntryType::REL_TABLE_ENTRY)
    SUBSET_DECLINE;
  const auto statement = boundFillSource(info, context);
  if (statement == nullptr) SUBSET_DECLINE;
  const auto& regular = statement->constCast<BoundRegularQuery>();
  if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
      regular.getPostSingleQuery()) SUBSET_DECLINE;
  const auto& single = *regular.getSingleQuery(0);
  if (single.getNumQueryParts() != 1) SUBSET_DECLINE;
  const auto& part = *single.getQueryPart(0);
  if (part.hasUpdatingClause() || part.getNumReadingClause() != 1 ||
      !part.hasProjectionBody() || part.hasProjectionBodyPredicate()) SUBSET_DECLINE;
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) SUBSET_DECLINE;
  const auto& match = clause->constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
      !match.hasPredicate()) SUBSET_DECLINE;
  const auto& body = *part.getProjectionBody();
  if (body.hasAggregateExpressions() || body.hasSkipOrLimit() || body.hasOrderByExpressions())
    SUBSET_DECLINE;
  const auto outputs = body.getProjectionExpressions();
  if (outputs.size() < 2) SUBSET_DECLINE;
  // Exactly one predicate: ca.P = cb.P.
  const auto predicate = match.getPredicate();
  if (predicate->expressionType != ExpressionType::EQUALS || predicate->getNumChildren() != 2)
    SUBSET_DECLINE;
  const auto lhs = predicate->getChild(0), rhs = predicate->getChild(1);
  if (lhs->expressionType != ExpressionType::PROPERTY ||
      rhs->expressionType != ExpressionType::PROPERTY) SUBSET_DECLINE;
  const auto& lp = lhs->constCast<PropertyExpression>();
  const auto& rp = rhs->constCast<PropertyExpression>();
  if (lp.getPropertyName() != rp.getPropertyName() ||
      lp.getVariableName() == rp.getVariableName()) SUBSET_DECLINE;
  // RETURN a.<pk>, b.<pk>, k.<p>...
  const auto endpointKey = [&](const Expr& e) -> std::optional<std::string> {
    if (e->expressionType != ExpressionType::PROPERTY) SUBSET_DECLINE;
    const auto& p = e->constCast<PropertyExpression>();
    if (!p.isPrimaryKey()) SUBSET_DECLINE;
    return p.getVariableName();
  };
  const auto a = endpointKey(outputs[0]), b = endpointKey(outputs[1]);
  if (!a || !b || *a == *b) SUBSET_DECLINE;
  const auto rels = allRels(match);
  std::shared_ptr<RelExpression> edge;
  for (const auto& rel : rels) {
    if (rel->getSrcNode()->getUniqueName() == *a && rel->getDstNode()->getUniqueName() == *b) {
      if (edge != nullptr) SUBSET_DECLINE;
      edge = rel;
    }
  }
  if (edge == nullptr || edge->isRecursive() || edge->getDirectionType() != RelDirectionType::SINGLE)
    SUBSET_DECLINE;
  SubsetIndex index{entry.getName(), info.getTableName(), tablesOf(*edge), {}, lp.getPropertyName(), {}};
  for (size_t i = 2; i < outputs.size(); ++i) {
    if (outputs[i]->expressionType != ExpressionType::PROPERTY) SUBSET_DECLINE;
    const auto& p = outputs[i]->constCast<PropertyExpression>();
    if (p.getVariableName() != edge->getUniqueName()) SUBSET_DECLINE;
    const auto& rel = carrier->constCast<RelTableCatalogEntry>();
    if (!rel.containsProperty(p.getPropertyName()) ||
        rel.getProperty(p.getPropertyName()).getType() != p.getDataType()) SUBSET_DECLINE;
    index.copied.push_back(p.getPropertyName());
  }
  std::vector<std::string> targets;
  for (const auto& column : info.getTargetColumns())
    if (!column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
        !column.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) targets.push_back(column);
  if (!targets.empty() && targets != index.copied) {
    std::string listed;
    for (const auto& t : targets) listed += t + ",";
    VLOG(2) << "Same-attribute edge index target columns: " << listed;
    SUBSET_DECLINE;
  }
  std::unordered_set<std::string> used{edge->getUniqueName()};
  const auto& src = edge->getSrcNode();
  const auto& dst = edge->getDstNode();
  // The two attribute paths start at the edge endpoints, in either order.
  std::optional<std::vector<Step>> left, right;
  for (const auto& [x, y] : {std::pair{lp.getVariableName(), rp.getVariableName()},
                             std::pair{rp.getVariableName(), lp.getVariableName()}}) {
    auto attempt = used;
    auto l = chain(src, x, rels, attempt);
    if (!l) continue;
    auto r = chain(dst, y, rels, attempt);
    if (!r) continue;
    if (attempt.size() != rels.size()) SUBSET_DECLINE;  // every rel accounted for
    left = std::move(l), right = std::move(r);
    break;
  }
  if (!left || !right || left->empty() || left->size() != right->size()) SUBSET_DECLINE;
  for (size_t i = 0; i < left->size(); ++i) {
    const auto& l = (*left)[i];
    const auto& r = (*right)[i];
    if (l.relTables != r.relTables || l.forward != r.forward || l.nextTables != r.nextTables)
      SUBSET_DECLINE;
  }
  const auto* graphs = match.getQueryGraphCollection();
  size_t nodes = 0;
  for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g)
    nodes += graphs->getQueryGraph(g)->getNumQueryNodes();
  if (nodes != 2 + 2 * left->size()) SUBSET_DECLINE;  // no other pattern nodes
  index.path = std::move(*left);
  return index;
}

// Key of the value a mandatory clause binds `node.P` to, if it does.
std::optional<std::string> valueKey(const Expr& value) {
  if (value->expressionType == ExpressionType::PARAMETER) return "$" + value->getUniqueName();
  if (value->expressionType != ExpressionType::LITERAL) return std::nullopt;
  const auto& literal = value->constCast<LiteralExpression>();
  if (literal.isNull()) return std::nullopt;
  return value->getDataType().toString() + ":" + literal.getValue().toString();
}

// Keys proved for `node` by this mandatory clause through the attribute path.
std::vector<std::string> provedKeys(const BoundMatchClause& match,
                                    const std::shared_ptr<NodeExpression>& node,
                                    const SubsetIndex& index) {
  const auto rels = allRels(match);
  std::vector<std::shared_ptr<NodeExpression>> frontier{node};
  for (const auto& step : index.path) {
    std::vector<std::shared_ptr<NodeExpression>> next;
    for (const auto& current : frontier)
      for (const auto& rel : rels) {
        if (rel->isRecursive() || rel->getDirectionType() != RelDirectionType::SINGLE ||
            tablesOf(*rel) != step.relTables) continue;
        const auto& from = step.forward ? rel->getSrcNode() : rel->getDstNode();
        const auto& to = step.forward ? rel->getDstNode() : rel->getSrcNode();
        if (from->getUniqueName() == current->getUniqueName() && tablesOf(*to) == step.nextTables)
          next.push_back(to);
      }
    frontier = std::move(next);
  }
  std::vector<std::string> keys;
  for (const auto& predicate : match.getConjunctivePredicates()) {
    if (predicate->expressionType != ExpressionType::EQUALS || predicate->getNumChildren() != 2)
      continue;
    for (idx_t side = 0; side < 2; ++side) {
      const auto property = predicate->getChild(side);
      if (property->expressionType != ExpressionType::PROPERTY) continue;
      const auto& p = property->constCast<PropertyExpression>();
      if (p.getPropertyName() != index.attribute) continue;
      const bool onEnd = std::any_of(frontier.begin(), frontier.end(), [&](const auto& n) {
        return n->getUniqueName() == p.getVariableName();
      });
      if (!onEnd) continue;
      if (auto key = valueKey(predicate->getChild(1 - side))) keys.push_back(*key);
    }
  }
  return keys;
}

bool mandatoryMatch(const BoundReadingClause* clause) {
  return clause->getClauseType() == ClauseType::MATCH &&
         clause->constCast<BoundMatchClause>().getMatchClauseType() == MatchClauseType::MATCH &&
         !clause->constCast<BoundMatchClause>().hasHint();
}

bool hasDistinctMatchCandidate(const BoundRegularQuery& regular) {
  for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
    const auto* query = regular.getSingleQuery(q);
    for (size_t p = 0; p < query->getNumQueryParts(); ++p) {
      const auto* part = query->getQueryPart(p);
      if (part->hasUpdatingClause() || !part->hasProjectionBody()) continue;
      const auto* body = part->getProjectionBody();
      if (!body->isDistinct() || body->hasAggregateExpressions()) continue;
      for (idx_t c = 0; c < part->getNumReadingClause(); ++c)
        if (mandatoryMatch(part->getReadingClause(c))) return true;
    }
  }
  return false;
}

// A subset read requires one value proof for each endpoint. The full proof
// path only derives such values from mandatory MATCH conjuncts of the form
// property = non-NULL literal/parameter, so fewer than two makes every
// same-attribute source inapplicable.
bool hasTwoAttributeValueProofs(const BoundRegularQuery& regular) {
  size_t count = 0;
  for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
    const auto* query = regular.getSingleQuery(q);
    for (size_t p = 0; p < query->getNumQueryParts(); ++p) {
      const auto* part = query->getQueryPart(p);
      for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
        const auto* clause = part->getReadingClause(c);
        if (!mandatoryMatch(clause)) continue;
        for (const auto& predicate : clause->constCast<BoundMatchClause>().getConjunctivePredicates()) {
          if (predicate->expressionType != ExpressionType::EQUALS ||
              predicate->getNumChildren() != 2) continue;
          for (idx_t side = 0; side < 2; ++side) {
            if (predicate->getChild(side)->expressionType == ExpressionType::PROPERTY &&
                valueKey(predicate->getChild(1 - side))) {
              if (++count >= 2) return true;
            }
          }
        }
      }
    }
  }
  return false;
}

bool hasPartitionedCountCandidate(const BoundRegularQuery& regular) {
  for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
    const auto* query = regular.getSingleQuery(q);
    for (size_t p = 1; p < query->getNumQueryParts(); ++p) {
      const auto* part = query->getQueryPart(p);
      if (part->hasUpdatingClause() || !part->hasProjectionBody() ||
          part->getNumReadingClause() != 2 || part->hasProjectionBodyPredicate() ||
          part->getReadingClause(0)->getClauseType() != ClauseType::UNWIND ||
          part->getReadingClause(1)->getClauseType() != ClauseType::MATCH ||
          part->getReadingClause(1)->constCast<BoundMatchClause>().getMatchClauseType() !=
              MatchClauseType::OPTIONAL_MATCH) continue;
      const auto* body = part->getProjectionBody();
      const auto& aggregates = body->getAggregateExpressions();
      if (body->isDistinct() || aggregates.size() != 1 ||
          aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
      const auto& count = aggregates[0]->constCast<AggregateFunctionExpression>();
      if (count.getFunction().name == "COUNT" && count.isDistinct()) return true;
    }
  }
  return false;
}

// Rows removed in part `from` may only be removed later by a filter on carried
// nodes: every projection from `from` up to (excluding) `to` must be a plain
// or DISTINCT projection.
bool filterCommutes(const NormalizedSingleQuery& query, size_t from, size_t to) {
  for (size_t p = from; p < to; ++p) {
    const auto* part = query.getQueryPart(p);
    if (part->hasUpdatingClause() || !part->hasProjectionBody()) return false;
    const auto* body = part->getProjectionBody();
    if (body->hasAggregateExpressions() || body->hasSkipOrLimit()) return false;
  }
  return true;
}

std::unordered_set<std::string> collectDependentVarNamesForSubset(const Expr& expression) {
  std::unordered_set<std::string> names;
  const std::function<void(const Expr&)> visit = [&](const Expr& e) {
    if (e == nullptr) return;
    if (e->expressionType == ExpressionType::PROPERTY) {
      names.insert(e->constCast<PropertyExpression>().getVariableName());
      return;
    }
    if (e->expressionType == ExpressionType::PATTERN || e->expressionType == ExpressionType::VARIABLE)
      names.insert(e->getUniqueName());
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*e)) visit(child);
  };
  visit(expression);
  return names;
}

bool rewriteQuery(NormalizedSingleQuery& query, const SubsetIndex& index, Binder& binder) {
  ScopedRouteInvocation routeInvocationScope;
  // key -> parts in which it is proved, per node unique name.
  std::unordered_map<std::string, std::vector<std::pair<size_t, std::string>>> proofs;
  for (size_t p = 0; p < query.getNumQueryParts(); ++p) {
    const auto* part = query.getQueryPart(p);
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
      const auto* clause = part->getReadingClause(c);
      if (!mandatoryMatch(clause)) continue;
      const auto& match = clause->constCast<BoundMatchClause>();
      const auto* graphs = match.getQueryGraphCollection();
      for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g)
        for (const auto& node : graphs->getQueryGraph(g)->getQueryNodes())
          for (auto& key : provedKeys(match, node, index))
            proofs[node->getUniqueName()].emplace_back(p, std::move(key));
    }
  }
  const auto provedFor = [&](const std::string& node, size_t part) {
    std::set<std::string> keys;
    const auto found = proofs.find(node);
    if (found == proofs.end()) return keys;
    for (const auto& [proofPart, key] : found->second)
      if (proofPart <= part || filterCommutes(query, part, proofPart)) keys.insert(key);
    return keys;
  };
  bool changed = false;
  for (size_t p = 0; p < query.getNumQueryParts(); ++p) {
    auto* part = query.getQueryPartUnsafe(p);
    if (!admitsQueryPart(p)) continue;
    if (part->hasUpdatingClause() || !part->hasProjectionBody()) continue;
    const auto* body = part->getProjectionBody();
    if (!body->isDistinct() || body->hasAggregateExpressions()) continue;
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
      auto* clause = part->getReadingClause(c);
      if (!mandatoryMatch(clause)) continue;
      auto& match = clause->cast<BoundMatchClause>();
      auto* graphs = match.getQueryGraphCollectionUnsafe();
      for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g) {
        auto* graph = graphs->getQueryGraphUnsafe(g);
        for (const auto& rel : graph->getQueryRels()) {
          if (rel->isRecursive() || tablesOf(*rel) != index.edgeTables) continue;
          const auto old = rel->getUniqueName();
          // q may be read only through copied properties of its own clause.
          bool readable = true;
          const auto checkUse = [&](const Expr& e, bool ownClause) {
            if (e == nullptr) return;
            if (!ownClause && collectDependentVarNamesForSubset(e).contains(old)) readable = false;
            if (!ownClause) return;
            PropertyExprCollector collector;
            collector.visit(e);
            for (const auto& item : collector.getPropertyExprs()) {
              const auto& property = item->constCast<PropertyExpression>();
              if (property.getVariableName() == old &&
                  std::find(index.copied.begin(), index.copied.end(), property.getPropertyName()) ==
                      index.copied.end()) readable = false;
            }
          };
          for (idx_t other = 0; other < part->getNumReadingClause(); ++other)
            checkUse(part->getReadingClause(other)->getPredicate(), other == c);
          for (const auto& e : body->getProjectionExpressions()) checkUse(e, false);
          for (const auto& e : body->getOrderByExpressions()) checkUse(e, false);
          checkUse(part->getProjectionBodyPredicate(), false);
          if (!readable) {
            VLOG(2) << "Same-attribute edge candidate " << old << " is read outside its clause";
            continue;
          }
          const auto srcKeys = provedFor(rel->getSrcNode()->getUniqueName(), p);
          const auto dstKeys = provedFor(rel->getDstNode()->getUniqueName(), p);
          const bool shared = std::any_of(srcKeys.begin(), srcKeys.end(),
                                          [&](const auto& key) { return dstKeys.contains(key); });
          VLOG(2) << "Same-attribute edge candidate " << old << ": src keys " << srcKeys.size()
                  << ", dst keys " << dstKeys.size() << ", shared " << shared;
          if (!shared) continue;
          if (!acceptRouteChoice(binder, "prepass.same_attribute_edges", "same-attribute:" + index.name + ":" + old))
            continue;
          auto subset = binder.createNonRecursiveQueryRel(
              rel->getVariableName(), binder.bindRelTableEntries({index.carrier}),
              rel->getSrcNode(), rel->getDstNode(), rel->getDirectionType());
          subset->setLeftNode(rel->getLeftNode());
          subset->setRightNode(rel->getRightNode());
          QueryGraph rebuilt;
          for (const auto& node : graph->getQueryNodes()) rebuilt.addQueryNode(node);
          for (const auto& other : graph->getQueryRels())
            rebuilt.addQueryRel(other->getUniqueName() == old ? subset : other);
          *graph = std::move(rebuilt);
          const std::function<void(Expr&)> rebind = [&](Expr& e) {
            if (e == nullptr) return;
            if (e->expressionType == ExpressionType::PROPERTY &&
                e->constCast<PropertyExpression>().getVariableName() == old) {
              e = subset->getPropertyExpression(e->constCast<PropertyExpression>().getPropertyName());
              return;
            }
            for (idx_t i = 0; i < e->getNumChildren(); ++i) {
              auto child = e->getChild(i);
              rebind(child);
              e->setChild(i, child);
            }
          };
          auto predicate = match.getPredicate();
          rebind(predicate);
          match.setPredicate(predicate);
          ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied same-attribute edge subset index: " << index.name;
          changed = true;
          break;  // the graph was rebuilt; revisit it on a later pass if needed
        }
      }
    }
  }
  return changed;
}

// ---------------------------------------------------------------------------
// Distinct endpoint path (e.g. BI17 ROOT_FORUM).
//
// A REL FILL of the form
//   MATCH (y)-[:R2]->(m)<-[:R1*l..u]-(x) RETURN DISTINCT x.<pk>, y.<pk>
// stores one edge per distinct endpoint pair of a simple chain. A query chain
// with the same steps (tables, directions, recursive bounds and semantics, no
// recursive predicates) may read that edge instead when every intermediate
// node and rel of the chain is private to it (not referenced, projected,
// bound earlier or shared with another pattern) and the chain's query part
// ends in a DISTINCT projection without aggregates: the part then emits the
// same set of tuples whether one or several witness paths join u and w.

struct PathStep {
  std::set<table_id_t> relTables;
  bool forward;
  std::set<table_id_t> nextTables;
  bool recursive = false;
  QueryRelType relType{};
  uint32_t lower = 0, upper = 0;
  bool operator==(const PathStep& o) const {
    return relTables == o.relTables && forward == o.forward && nextTables == o.nextTables &&
           recursive == o.recursive && relType == o.relType && lower == o.lower && upper == o.upper;
  }
};

struct PathIndex {
  std::string name;
  std::string carrier;
  std::set<table_id_t> startTables, endTables;
  std::vector<PathStep> steps;
};

std::optional<PathStep> stepOf(const RelExpression& rel, bool forward, const NodeExpression& next) {
  if (rel.getDirectionType() != RelDirectionType::SINGLE) return std::nullopt;
  PathStep step{tablesOf(rel), forward, tablesOf(next)};
  if (rel.isRecursive()) {
    const auto* info = rel.getRecursiveInfo();
    if (info == nullptr || info->bindData == nullptr || info->nodePredicate != nullptr ||
        info->relPredicate != nullptr) return std::nullopt;
    step.recursive = true;
    step.relType = rel.getRelType();
    step.lower = info->bindData->lowerBound;
    step.upper = info->bindData->upperBound;
  }
  return step;
}

#define PATH_DECLINE                                                    \
  do {                                                                  \
    VLOG(2) << "Distinct endpoint path index declined at " << __LINE__; \
    return std::nullopt;                                                \
  } while (0)

std::optional<PathIndex> provePath(const IndexCatalogEntry& entry, const FillIndexAuxInfo& info,
                                   main::ClientContext& context, size_t minSteps = 2) {
  if (info.getFillType() != FillEntryType::REL) PATH_DECLINE;
  if (!info.isRewriteReady() || info.getSourceQuery().empty()) PATH_DECLINE;
  if (!allowed(info.getTableName())) PATH_DECLINE;
  for (const auto& column : info.getTargetColumns())
    if (!column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
        !column.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) PATH_DECLINE;
  const auto statement = boundFillSource(info, context);
  if (statement == nullptr) PATH_DECLINE;
  const auto& regular = statement->constCast<BoundRegularQuery>();
  if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
      regular.getPostSingleQuery()) PATH_DECLINE;
  const auto& single = *regular.getSingleQuery(0);
  if (single.getNumQueryParts() != 1) PATH_DECLINE;
  const auto& part = *single.getQueryPart(0);
  if (part.hasUpdatingClause() || part.getNumReadingClause() != 1 ||
      !part.hasProjectionBody() || part.hasProjectionBodyPredicate()) PATH_DECLINE;
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) PATH_DECLINE;
  const auto& match = clause->constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
      match.hasPredicate()) PATH_DECLINE;
  const auto& body = *part.getProjectionBody();
  if (!body.isDistinct() || body.hasAggregateExpressions() || body.hasSkipOrLimit() ||
      body.hasOrderByExpressions()) PATH_DECLINE;
  const auto outputs = body.getProjectionExpressions();
  if (outputs.size() != 2) PATH_DECLINE;
  std::string ends[2];
  for (int i = 0; i < 2; ++i) {
    if (outputs[i]->expressionType != ExpressionType::PROPERTY) PATH_DECLINE;
    const auto& p = outputs[i]->constCast<PropertyExpression>();
    if (!p.isPrimaryKey()) PATH_DECLINE;
    ends[i] = p.getVariableName();
  }
  if (ends[0] == ends[1]) PATH_DECLINE;
  const auto* graphs = match.getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) PATH_DECLINE;
  const auto* graph = graphs->getQueryGraph(0);
  const auto rels = graph->getQueryRels();
  if (!graph->containsQueryNode(ends[0]) || !graph->containsQueryNode(ends[1])) PATH_DECLINE;
  PathIndex index{entry.getName(), info.getTableName(),
                  tablesOf(*graph->getQueryNode(ends[0])), tablesOf(*graph->getQueryNode(ends[1])), {}};
  std::unordered_set<std::string> used;
  auto current = graph->getQueryNode(ends[0]);
  while (current->getUniqueName() != ends[1]) {
    std::shared_ptr<RelExpression> next;
    for (const auto& rel : rels) {
      if (used.contains(rel->getUniqueName())) continue;
      if (rel->getSrcNode()->getUniqueName() == current->getUniqueName() ||
          rel->getDstNode()->getUniqueName() == current->getUniqueName()) {
        if (next != nullptr) PATH_DECLINE;  // branching
        next = rel;
      }
    }
    if (next == nullptr || index.steps.size() >= 8) PATH_DECLINE;
    used.insert(next->getUniqueName());
    const bool forward = next->getSrcNode()->getUniqueName() == current->getUniqueName();
    current = forward ? next->getDstNode() : next->getSrcNode();
    auto step = stepOf(*next, forward, *current);
    if (!step) PATH_DECLINE;
    index.steps.push_back(std::move(*step));
  }
  // A single recursive step (e.g. ROOT_POST) is RewriterV4's variadic index.
  if (index.steps.size() < minSteps || used.size() != rels.size() ||
      graph->getNumQueryNodes() != index.steps.size() + 1) PATH_DECLINE;
  return index;
}

bool rewritePathQuery(NormalizedSingleQuery& query, const PathIndex& index, Binder& binder) {
  ScopedRouteInvocation routeInvocationScope;
  bool changed = false;
  std::unordered_set<std::string> earlier;  // names projected by earlier parts
  for (size_t p = 0; p < query.getNumQueryParts(); ++p) {
    auto* part = query.getQueryPartUnsafe(p);
    const auto remember = [&]() {
      if (!part->hasProjectionBody()) return;
      for (const auto& e : part->getProjectionBody()->getProjectionExpressions()) {
        earlier.insert(e->getUniqueName());
        for (const auto& name : collectDependentVarNamesForSubset(e)) earlier.insert(name);
      }
    };
    if (!admitsQueryPart(p) || part->hasUpdatingClause() || !part->hasProjectionBody() ||
        !part->getProjectionBody()->isDistinct() ||
        part->getProjectionBody()->hasAggregateExpressions()) {
      remember();
      continue;
    }
    const auto* body = part->getProjectionBody();
    std::unordered_set<std::string> referenced;
    const auto reference = [&](const Expr& e) {
      if (e == nullptr) return;
      referenced.insert(e->getUniqueName());
      for (const auto& name : collectDependentVarNamesForSubset(e)) referenced.insert(name);
    };
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c)
      reference(part->getReadingClause(c)->getPredicate());
    for (const auto& e : body->getProjectionExpressions()) reference(e);
    for (const auto& e : body->getOrderByExpressions()) reference(e);
    reference(part->getProjectionBodyPredicate());
    // How many graphs of this part mention each node.
    std::unordered_map<std::string, int> mentions;
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
      const auto* clause = part->getReadingClause(c);
      if (clause->getClauseType() != ClauseType::MATCH) continue;
      const auto* graphs = clause->constCast<BoundMatchClause>().getQueryGraphCollection();
      for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g)
        for (const auto& node : graphs->getQueryGraph(g)->getQueryNodes()) ++mentions[node->getUniqueName()];
    }
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
      auto* clause = part->getReadingClause(c);
      if (!mandatoryMatch(clause)) continue;
      auto* graphs = clause->cast<BoundMatchClause>().getQueryGraphCollectionUnsafe();
      for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g) {
        auto* graph = graphs->getQueryGraphUnsafe(g);
        for (bool again = true; again;) {
          again = false;
          const auto rels = graph->getQueryRels();
          const auto degree = [&](const std::string& node) {
            return std::count_if(rels.begin(), rels.end(), [&](const auto& rel) {
              return rel->getSrcNode()->getUniqueName() == node ||
                     rel->getDstNode()->getUniqueName() == node;
            });
          };
          const auto privateNode = [&](const std::string& node) {
            return degree(node) == 2 && mentions[node] == 1 && !referenced.contains(node) &&
                   !earlier.contains(node);
          };
          for (const auto& start : graph->getQueryNodes()) {
            if (tablesOf(*start) != index.startTables) continue;
            std::vector<std::shared_ptr<RelExpression>> chainRels;
            std::vector<std::string> inner;
            auto current = start;
            bool ok = true;
            for (size_t s = 0; s < index.steps.size() && ok; ++s) {
              if (s > 0 && !privateNode(current->getUniqueName())) { ok = false; break; }
              std::shared_ptr<RelExpression> chosen;
              std::shared_ptr<NodeExpression> reached;
              for (const auto& rel : rels) {
                if (std::find(chainRels.begin(), chainRels.end(), rel) != chainRels.end()) continue;
                const auto& step = index.steps[s];
                const auto& from = step.forward ? rel->getSrcNode() : rel->getDstNode();
                const auto& to = step.forward ? rel->getDstNode() : rel->getSrcNode();
                if (from->getUniqueName() != current->getUniqueName()) continue;
                const auto actual = stepOf(*rel, step.forward, *to);
                if (!actual || !(*actual == step) || referenced.contains(rel->getUniqueName())) continue;
                chosen = rel;
                reached = to;
                break;
              }
              if (chosen == nullptr) { ok = false; break; }
              chainRels.push_back(chosen);
              if (s > 0) inner.push_back(current->getUniqueName());
              current = reached;
            }
            if (!ok || current->getUniqueName() == start->getUniqueName() ||
                tablesOf(*current) != index.endTables) continue;
            if (!acceptRouteChoice(binder, "prepass.distinct_endpoint_paths", "endpoint-path:" + index.name + ":" + chainRels.front()->getUniqueName()))
              continue;
            auto shortcut = binder.createNonRecursiveQueryRel(
                chainRels.front()->getVariableName(), binder.bindRelTableEntries({index.carrier}),
                start, current, RelDirectionType::SINGLE);
            shortcut->setLeftNode(start);
            shortcut->setRightNode(current);
            QueryGraph rebuilt;
            for (const auto& node : graph->getQueryNodes())
              if (std::find(inner.begin(), inner.end(), node->getUniqueName()) == inner.end())
                rebuilt.addQueryNode(node);
            bool placed = false;
            for (const auto& rel : rels) {
              if (std::find(chainRels.begin(), chainRels.end(), rel) == chainRels.end()) {
                rebuilt.addQueryRel(rel);
              } else if (!placed) {
                rebuilt.addQueryRel(shortcut);
                placed = true;
              }
            }
            *graph = std::move(rebuilt);
            ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied distinct endpoint path index: " << index.name;
            changed = again = true;
            break;
          }
        }
      }
    }
    remember();
  }
  return changed;
}

// ---------------------------------------------------------------------------
// Partitioned distinct count (e.g. BI4 BI4_MESSAGE_COUNT).
//
// Functional steps are proved by fill::functionalRelation (schema facts:
// catalog multiplicity or the dataset declaration stored with the database,
// e.g. the LDBC SNB cardinalities in tools/schema_facts/ldbc-snb-bi.yaml:
//   REPLYOF     src -> dst : a Comment replies to exactly one Message
//   CONTAINEROF dst -> src : a Post lies in exactly one Forum
//   HASCREATOR  src -> dst : a Message has exactly one creator
//   ISLOCATEDIN src -> dst : a Person, Message or Organisation has one place
//   ISPARTOF    src -> dst : a City lies in one Country, a Country in one Continent).
// A recursive step is functional when its single-hop relation is.
//
// A REL FILL
//   MATCH (g)-[:S1]->(..)-[..]-(m)-[..]->(k) RETURN g.<pk>, k.<pk>, count(*)
// (a step may be a distinct endpoint path FILL such as ROOT_POST, read as its
// defining chain) stores per (g, k) the number of chain instances. When every
// step from m towards g and towards k is functional, each m has one g and one
// k, so the stored count is the number of distinct m per (g, k), and the
// groups for different g partition the m. A query part
//   UNWIND L AS g OPTIONAL MATCH <same chain from g to k> WITH k, count(DISTINCT m)
// then equals SUM over the (g, k) edge of that stored count, provided the
// rows entering the part carry each k once and L holds distinct g:
//  * L is collect(x) as the only output of a part without reading clauses,
//    whose input part groups by exactly x (so x is distinct), and
//  * the preceding part is DISTINCT over exactly {L, k}, with L a value of
//    that single-row global collect, so each k appears on one row.
// The null-to-zero SUM keeps COUNT's 0 for a k without any message.

bool functionalTraversal(const std::vector<TableCatalogEntry*>& entries, bool fromSource,
                         main::ClientContext& context) {
  return fill::functionalRelation(entries, fromSource, context);
}

struct ChainStep {
  PathStep step;
  std::vector<TableCatalogEntry*> entries;
};

struct PartitionIndex {
  std::string name;
  std::string carrier;
  std::string column;  // stored count
  std::vector<ChainStep> steps;  // from g to k
  std::set<table_id_t> groupTables, keyTables;
  size_t countNode = 0;  // position of m in the chain (0 = g)
};

#define PARTITION_DECLINE                                                    \
  do {                                                                       \
    VLOG(2) << "Partitioned distinct count index declined at " << __LINE__; \
    return std::nullopt;                                                     \
  } while (0)

std::optional<PartitionIndex> provePartition(const IndexCatalogEntry& entry,
                                             const FillIndexAuxInfo& info,
                                             const std::vector<PathIndex>& paths,
                                             main::ClientContext& context, Binder& binder) {
  if (info.getFillType() != FillEntryType::REL || !info.isRewriteReady() ||
      info.getSourceQuery().empty() || !allowed(info.getTableName())) PARTITION_DECLINE;
  std::vector<std::string> targets;
  for (const auto& column : info.getTargetColumns())
    if (!column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
        !column.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) targets.push_back(column);
  if (targets.size() != 1) PARTITION_DECLINE;
  auto* carrier = context.getCatalog()->getTableCatalogEntry(
      context.getTransaction(), info.getTableName(), context.useInternalCatalogEntry());
  if (carrier == nullptr || carrier->getType() != CatalogEntryType::REL_TABLE_ENTRY ||
      !carrier->containsProperty(targets[0]) ||
      carrier->getProperty(targets[0]).getType().getLogicalTypeID() != LogicalTypeID::INT64)
    PARTITION_DECLINE;
  // The FILL must be the table's only writer, so each (g, k) holds one edge.
  size_t writers = 0;
  for (auto* other : context.getCatalog()->getExtendedIndexEntries(context.getTransaction()))
    if (const auto* o = dynamic_cast<const FillIndexAuxInfo*>(&other->getAuxInfo());
        o != nullptr && o->getTableName() == info.getTableName()) ++writers;
  if (writers != 1) PARTITION_DECLINE;
  const auto statement = boundFillSource(info, context);
  if (statement == nullptr) PARTITION_DECLINE;
  const auto& regular = statement->constCast<BoundRegularQuery>();
  if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
      regular.getPostSingleQuery()) PARTITION_DECLINE;
  const auto& single = *regular.getSingleQuery(0);
  if (single.getNumQueryParts() != 1) PARTITION_DECLINE;
  const auto& part = *single.getQueryPart(0);
  if (part.hasUpdatingClause() || part.getNumReadingClause() != 1 ||
      !part.hasProjectionBody() || part.hasProjectionBodyPredicate()) PARTITION_DECLINE;
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) PARTITION_DECLINE;
  const auto& match = clause->constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
      match.hasPredicate()) PARTITION_DECLINE;
  const auto& body = *part.getProjectionBody();
  if (body.isDistinct() || body.hasSkipOrLimit() || body.hasOrderByExpressions()) PARTITION_DECLINE;
  const auto outputs = body.getProjectionExpressions();
  const auto aggregates = body.getAggregateExpressions();
  if (outputs.size() != 3 || aggregates.size() != 1 ||
      aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION ||
      outputs[2]->getUniqueName() != aggregates[0]->getUniqueName()) PARTITION_DECLINE;
  const auto& count = aggregates[0]->constCast<AggregateFunctionExpression>();
  if (count.getFunction().name != "COUNT_STAR" || count.isDistinct()) PARTITION_DECLINE;
  std::string ends[2];
  for (int i = 0; i < 2; ++i) {
    if (outputs[i]->expressionType != ExpressionType::PROPERTY) PARTITION_DECLINE;
    const auto& p = outputs[i]->constCast<PropertyExpression>();
    if (!p.isPrimaryKey()) PARTITION_DECLINE;
    ends[i] = p.getVariableName();
  }
  const auto* graphs = match.getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) PARTITION_DECLINE;
  const auto* graph = graphs->getQueryGraph(0);
  if (!graph->containsQueryNode(ends[0]) || !graph->containsQueryNode(ends[1])) PARTITION_DECLINE;
  const auto rels = graph->getQueryRels();
  PartitionIndex index{entry.getName(), info.getTableName(), targets[0], {},
                       tablesOf(*graph->getQueryNode(ends[0])), tablesOf(*graph->getQueryNode(ends[1]))};
  std::unordered_set<std::string> used;
  auto current = graph->getQueryNode(ends[0]);
  while (current->getUniqueName() != ends[1]) {
    std::shared_ptr<RelExpression> next;
    for (const auto& rel : rels) {
      if (used.contains(rel->getUniqueName())) continue;
      if (rel->getSrcNode()->getUniqueName() == current->getUniqueName() ||
          rel->getDstNode()->getUniqueName() == current->getUniqueName()) {
        if (next != nullptr) PARTITION_DECLINE;
        next = rel;
      }
    }
    if (next == nullptr || index.steps.size() >= 8) PARTITION_DECLINE;
    used.insert(next->getUniqueName());
    const bool forward = next->getSrcNode()->getUniqueName() == current->getUniqueName();
    current = forward ? next->getDstNode() : next->getSrcNode();
    // A step over a distinct endpoint path FILL is read as its defining chain.
    const auto path = std::find_if(paths.begin(), paths.end(), [&](const PathIndex& p) {
      std::set<table_id_t> carrierTables;
      for (auto* e : binder.bindRelTableEntries({p.carrier})) carrierTables.insert(e->getTableID());
      return p.steps.size() == 1 && carrierTables == tablesOf(*next);
    });
    if (path != paths.end()) {
      // The FILL edge points from the path start (x) to its end (y).
      PathStep step = path->steps[0];
      if (forward) {
        if (path->startTables != tablesOf(*(forward ? next->getSrcNode() : next->getDstNode())) ||
            path->endTables != tablesOf(*current)) PARTITION_DECLINE;
      } else {
        if (path->endTables != tablesOf(*next->getDstNode()) ||
            path->startTables != tablesOf(*current)) PARTITION_DECLINE;
        step.forward = !step.forward;
        step.nextTables = path->startTables;
      }
      // This step is traversed through the materialized carrier. Its schema
      // bounds endpoint multiplicity even when physical parent labels share
      // a source table and have no union-wide uniqueness constraint.
      index.steps.push_back({step, binder.bindRelTableEntries({path->carrier})});
      continue;
    }
    if (next->isRecursive()) PARTITION_DECLINE;
    auto step = stepOf(*next, forward, *current);
    if (!step) PARTITION_DECLINE;
    index.steps.push_back({std::move(*step), next->getEntries()});
  }
  if (index.steps.size() < 2 || used.size() != rels.size() ||
      graph->getNumQueryNodes() != index.steps.size() + 1) PARTITION_DECLINE;
  // m is the node before k; every step from m outward must be functional.
  index.countNode = index.steps.size() - 1;
  for (size_t s = 0; s < index.countNode; ++s) {
    // Step s joins node s and s+1; from m it is traversed from s+1 to s.
    const auto& step = index.steps[s];
    if (!functionalTraversal(step.entries, !step.step.forward, context)) PARTITION_DECLINE;
  }
  for (size_t s = index.countNode; s < index.steps.size(); ++s) {
    const auto& step = index.steps[s];
    if (step.step.recursive || !functionalTraversal(step.entries, step.step.forward, context)) PARTITION_DECLINE;
  }
  return index;
}

bool sameName(const Expr& e, const std::string& name) { return e != nullptr && e->getUniqueName() == name; }

// L (unique name) is collect(x) of a part without reading clauses whose input
// part groups by exactly x. Returns the producing part index.
std::optional<size_t> distinctCollect(const NormalizedSingleQuery& query, size_t before,
                                      const std::string& list) {
  for (size_t c = 1; c < before; ++c) {
    const auto* part = query.getQueryPart(c);
    if (!part->hasProjectionBody()) continue;
    const auto* body = part->getProjectionBody();
    const auto outputs = body->getProjectionExpressions();
    if (std::none_of(outputs.begin(), outputs.end(), [&](const auto& e) { return sameName(e, list); }))
      continue;
    const auto aggregates = body->getAggregateExpressions();
    if (part->getNumReadingClause() != 0 || part->hasUpdatingClause() || outputs.size() != 1 ||
        aggregates.size() != 1 || !body->getGroupByExpressions().empty() ||
        part->hasProjectionBodyPredicate() || body->hasSkipOrLimit()) return std::nullopt;
    if (aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION) return std::nullopt;
    const auto& collect = aggregates[0]->constCast<AggregateFunctionExpression>();
    if (collect.getFunction().name != "COLLECT" || collect.isDistinct() ||
        collect.getNumChildren() != 1) return std::nullopt;
    const auto element = collect.getChild(0)->getUniqueName();
    const auto* input = query.getQueryPart(c - 1)->getProjectionBody();
    if (input == nullptr) return std::nullopt;
    const auto groups = input->getGroupByExpressions();
    const bool grouped = input->hasAggregateExpressions() && groups.size() == 1 && sameName(groups[0], element);
    const auto inputs = input->getProjectionExpressions();
    const bool distinct = input->isDistinct() && !input->hasAggregateExpressions() &&
                          inputs.size() == 1 && sameName(inputs[0], element);
    if (!grouped && !distinct) return std::nullopt;
    return c;
  }
  return std::nullopt;
}

Expr makeSumOf(Expr input, const Expr& original, main::ClientContext& context) {
  expression_vector children{std::move(input)};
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
  auto result = std::make_shared<AggregateFunctionExpression>(
      std::move(function), std::move(data), std::move(children), original->getUniqueName());
  result->setParsedName(original->getParsedName());
  result->setRawNameVariables(original->getRawNameVariables());
  if (original->hasAlias()) result->setAlias(original->getAlias());
  return result;
}

bool rewritePartitionQuery(NormalizedSingleQuery& query, const PartitionIndex& index,
                           main::ClientContext& context, Binder& binder) {
  ScopedRouteInvocation routeInvocationScope;
  bool changed = false;
  for (size_t e = 1; e < query.getNumQueryParts(); ++e) {
    auto* part = query.getQueryPartUnsafe(e);
    if (!admitsQueryPart(e)) continue;
    if (part->hasUpdatingClause() || !part->hasProjectionBody() || part->getNumReadingClause() != 2 ||
        part->hasProjectionBodyPredicate()) continue;
    auto* body = part->getProjectionBodyUnsafe();
    const auto groups = body->getGroupByExpressions();
    const auto aggregates = body->getAggregateExpressions();
    if (body->isDistinct() || groups.size() != 1 || aggregates.size() != 1 ||
        aggregates[0]->expressionType != ExpressionType::AGGREGATE_FUNCTION) continue;
    const auto& count = aggregates[0]->constCast<AggregateFunctionExpression>();
    if (count.getFunction().name != "COUNT" || !count.isDistinct() || count.getNumChildren() != 1) continue;
    const auto* unwindClause = part->getReadingClause(0);
    auto* matchClause = part->getReadingClause(1);
    if (unwindClause->getClauseType() != ClauseType::UNWIND ||
        matchClause->getClauseType() != ClauseType::MATCH) continue;
    auto& match = matchClause->cast<BoundMatchClause>();
    if (match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH || match.hasPredicate() ||
        match.hasHint()) continue;
    const auto& unwind = unwindClause->constCast<BoundUnwindClause>();
    const auto list = unwind.getInExpr();
    const auto group = unwind.getOutExpr();
    if (list == nullptr || group == nullptr) continue;
    auto* graphs = match.getQueryGraphCollectionUnsafe();
    if (graphs->getNumQueryGraphs() != 1) continue;
    auto* graph = graphs->getQueryGraphUnsafe(0);
    const auto key = groups[0];
    if (!graph->containsQueryNode(group->getUniqueName()) || !graph->containsQueryNode(key->getUniqueName()))
      continue;
    const auto start = graph->getQueryNode(group->getUniqueName());
    const auto end = graph->getQueryNode(key->getUniqueName());
    if (tablesOf(*start) != index.groupTables || tablesOf(*end) != index.keyTables) continue;
    // Outputs: exactly the key and the count.
    const auto outputs = body->getProjectionExpressions();
    if (outputs.size() != 2 ||
        std::none_of(outputs.begin(), outputs.end(), [&](const auto& o) { return sameName(o, key->getUniqueName()); }) ||
        std::none_of(outputs.begin(), outputs.end(), [&](const auto& o) { return sameName(o, aggregates[0]->getUniqueName()); }))
      continue;
    // Walk the query chain from g to k with the index steps.
    const auto rels = graph->getQueryRels();
    if (rels.size() != index.steps.size() || graph->getNumQueryNodes() != index.steps.size() + 1) continue;
    std::vector<std::shared_ptr<RelExpression>> chain;
    auto current = start;
    std::shared_ptr<NodeExpression> countNode;
    bool ok = true;
    for (size_t s = 0; s < index.steps.size() && ok; ++s) {
      std::shared_ptr<RelExpression> chosen;
      std::shared_ptr<NodeExpression> reached;
      for (const auto& rel : rels) {
        if (std::find(chain.begin(), chain.end(), rel) != chain.end()) continue;
        const auto& step = index.steps[s].step;
        const auto& from = step.forward ? rel->getSrcNode() : rel->getDstNode();
        const auto& to = step.forward ? rel->getDstNode() : rel->getSrcNode();
        if (from->getUniqueName() != current->getUniqueName()) continue;
        const auto actual = stepOf(*rel, step.forward, *to);
        if (!actual || !(*actual == step)) continue;
        chosen = rel;
        reached = to;
        break;
      }
      if (chosen == nullptr) { ok = false; break; }
      chain.push_back(chosen);
      current = reached;
      if (s + 1 == index.countNode) countNode = current;
    }
    if (!ok || current->getUniqueName() != end->getUniqueName() || countNode == nullptr ||
        !sameName(count.getChild(0), countNode->getUniqueName())) continue;
    // Rows entering the part: the previous part is DISTINCT over exactly {L, k}
    // and L is a distinct single-row collect.
    const auto* previous = query.getQueryPart(e - 1)->getProjectionBody();
    if (previous == nullptr || !previous->isDistinct() || previous->hasAggregateExpressions()) continue;
    const auto carried = previous->getProjectionExpressions();
    if (carried.size() != 2 ||
        std::none_of(carried.begin(), carried.end(), [&](const auto& c) { return sameName(c, list->getUniqueName()); }) ||
        std::none_of(carried.begin(), carried.end(), [&](const auto& c) { return sameName(c, key->getUniqueName()); }))
      continue;
    if (!distinctCollect(query, e, list->getUniqueName())) continue;
    if (!acceptRouteChoice(binder, "prepass.partitioned_counts", "partition:" + index.name + ":" + countNode->getUniqueName()))
      continue;
    // Rewrite: OPTIONAL MATCH (g)-[r:carrier]->(k), SUM(coalesce(r.count, 0)).
    auto edge = binder.createNonRecursiveQueryRel(
        "", binder.bindRelTableEntries({index.carrier}), start, end, RelDirectionType::SINGLE);
    edge->setLeftNode(start);
    edge->setRightNode(end);
    QueryGraph rebuilt;
    rebuilt.addQueryNode(start);
    rebuilt.addQueryNode(end);
    rebuilt.addQueryRel(edge);
    *graph = std::move(rebuilt);
    auto* eb = binder.getExpressionBinder();
    // A missing edge contributes 0, so a key without any edge keeps COUNT's 0.
    const auto original = aggregates[0]->getUniqueName();
    auto stored = edge->getPropertyExpression(index.column);
    auto value = std::make_shared<CaseExpression>(LogicalType::INT64(), stored,
                                                  "idx_coalesce_zero(" + stored->getUniqueName() + ")");
    value->addCaseAlternative(eb->bindNullOperatorExpression(ExpressionType::IS_NULL, {stored}),
                              eb->createLiteralExpression(Value(int64_t{0})));
    auto sum = makeSumOf(value, aggregates[0], context);
    expression_vector projections;
    for (const auto& o : outputs) projections.push_back(sameName(o, original) ? sum : o);
    body->setProjectionExpressions(std::move(projections));
    body->setAggregateExpressions({sum});
    ++::neug::binder::committedIndexRewrites, LOG(INFO) << "Successfully applied partitioned distinct count index: "
              << index.name;
    changed = true;
  }
  return changed;
}

// ---------------------------------------------------------------------------
// Shared endpoint key (e.g. LSQB Q3 Person.countryId).
//
// A NODE FILL of the form
//   MATCH (x:T)-[:R1]->(m)-[:R2]->(y:U) RETURN x.<pk>, y.<pk>
// stores on x the primary key of the U node its chain reaches, plus the
// number of chains in its row-count state. When every step is functional in
// its walking direction (schema facts, see fill::functionalRelation),
// x has at most one chain, so the state is 1 exactly when the chain exists
// and the stored key then names its unique end node.
//
// A query node y:U whose every pattern edge belongs to k >= 2 such chains
// from x1..xk, with private inner nodes and rels, contributes to each row of
// the other variables exactly the number of y reached by all k chains: one
// when every xi has its chain and all of them end at the same y, zero
// otherwise. Keys are unique within U, and the state is 0 or 1, so that is
//   x1.state > 0 AND x1.key = xi.key AND x1.state = xi.state  (i = 2..k)
// provided y itself is not read anywhere (no property, projection, predicate
// or later part). The chains and y are removed; each xi stays bound in its
// clause (a clause left with only already bound nodes is dropped), and the
// predicate goes to the first clause after which every xi is bound.

struct KeyPushdown {
  std::string name;
  std::string column;    // stored end key
  std::string rowCount;  // FILL row-count state
  TableCatalogEntry* table = nullptr;
  table_id_t startTable = 0, endTable = 0;
  std::vector<PathStep> steps;  // from x to y
};

struct CachedKeyPushdown {
  std::string schema;
  KeyPushdown proof;
};
static thread_local std::unordered_map<std::string, CachedKeyPushdown> cachedKeyPushdowns;

#define KEY_DECLINE                                                      \
  do {                                                                   \
    VLOG(2) << "Shared endpoint key index declined at " << __LINE__;     \
    return std::nullopt;                                                 \
  } while (0)

std::optional<KeyPushdown> proveKeyPushdown(const IndexCatalogEntry& entry,
                                            const FillIndexAuxInfo& info,
                                            main::ClientContext& context,
                                            std::optional<std::string>& schemaSnapshot) {
  if (info.getFillType() != FillEntryType::NODE) KEY_DECLINE;
  if (!info.isRewriteReady() || info.getSourceQuery().empty()) KEY_DECLINE;
  if (!allowed(info.getTableName())) KEY_DECLINE;
  const auto& pattern = info.getPatternIR();
  if (pattern.relsInfo.empty() || pattern.relsInfo.size() > 8 ||
      pattern.nodesInfo.size() != pattern.relsInfo.size() + 1 ||
      !info.getPredicateTemplates().empty() || !info.getExistsPredicates().empty())
    KEY_DECLINE;
  std::vector<std::string> columns;
  for (const auto& column : info.getTargetColumns())
    if (!column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) &&
        !column.starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) columns.push_back(column);
  const auto rowCount = info.getRowCountColumn();
  if (columns.size() != 1 || !rowCount.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX))
    KEY_DECLINE;
  auto* table = resolveFillTargetTable(info, context);
  if (table == nullptr || !table->containsProperty(columns[0]) || !table->containsProperty(rowCount) ||
      table->getProperty(rowCount).getType().getLogicalTypeID() != LogicalTypeID::INT64) KEY_DECLINE;
  // The FILL source and its typed schema fully determine this proof. Reuse
  // successful proofs only when every transaction-visible schema definition
  // used by binding still matches. Refresh the table pointer from this query.
  const std::string cacheKey = entry.getName() + '\0' + info.getSourceQuery() + '\0' +
      info.getTableName() + '\0' + columns[0] + '\0' + rowCount;
  const auto visibleSchema = [&]() -> const std::string& {
    if (!schemaSnapshot) schemaSnapshot = snapshotFillSourceSchema(context);
    return *schemaSnapshot;
  };
  if (!context.useInternalCatalogEntry()) {
    if (const auto found = cachedKeyPushdowns.find(cacheKey); found != cachedKeyPushdowns.end() &&
        found->second.schema == visibleSchema()) {
      auto proof = found->second.proof;
      for (const auto& step : proof.steps) {
        std::vector<TableCatalogEntry*> relations;
        for (auto id : step.relTables)
          relations.push_back(context.getCatalog()->getTableCatalogEntry(context.getTransaction(), id));
        if (!functionalTraversal(relations, step.forward, context)) KEY_DECLINE;
      }
      proof.table = table;
      return proof;
    }
  }
  const auto statement = boundFillSource(info, context);
  if (statement == nullptr) KEY_DECLINE;
  const auto& regular = statement->constCast<BoundRegularQuery>();
  if (regular.getNumSingleQueries() != 1 || !regular.getPreQueryPart().empty() ||
      regular.getPostSingleQuery()) KEY_DECLINE;
  const auto& single = *regular.getSingleQuery(0);
  if (single.getNumQueryParts() != 1) KEY_DECLINE;
  const auto& part = *single.getQueryPart(0);
  if (part.hasUpdatingClause() || part.getNumReadingClause() != 1 ||
      !part.hasProjectionBody() || part.hasProjectionBodyPredicate()) KEY_DECLINE;
  const auto* clause = part.getReadingClause(0);
  if (clause->getClauseType() != ClauseType::MATCH) KEY_DECLINE;
  const auto& match = clause->constCast<BoundMatchClause>();
  if (match.getMatchClauseType() != MatchClauseType::MATCH || match.hasHint() ||
      match.hasPredicate()) KEY_DECLINE;
  const auto& body = *part.getProjectionBody();
  if (body.hasAggregateExpressions() || body.hasSkipOrLimit() || body.hasOrderByExpressions())
    KEY_DECLINE;
  const auto outputs = body.getProjectionExpressions();
  if (outputs.size() != 2) KEY_DECLINE;
  std::string ends[2];
  for (int i = 0; i < 2; ++i) {
    if (outputs[i]->expressionType != ExpressionType::PROPERTY) KEY_DECLINE;
    const auto& p = outputs[i]->constCast<PropertyExpression>();
    if (!p.isPrimaryKey()) KEY_DECLINE;
    ends[i] = p.getVariableName();
  }
  if (ends[0] == ends[1]) KEY_DECLINE;
  if (table->getProperty(columns[0]).getType().getLogicalTypeID() !=
      outputs[1]->getDataType().getLogicalTypeID()) KEY_DECLINE;
  const auto* graphs = match.getQueryGraphCollection();
  if (graphs->getNumQueryGraphs() != 1) KEY_DECLINE;
  const auto* graph = graphs->getQueryGraph(0);
  if (!graph->containsQueryNode(ends[0]) || !graph->containsQueryNode(ends[1])) KEY_DECLINE;
  const auto start = tablesOf(*graph->getQueryNode(ends[0]));
  const auto end = tablesOf(*graph->getQueryNode(ends[1]));
  if (start != std::set<table_id_t>{table->getTableID()} || end.size() != 1) KEY_DECLINE;
  KeyPushdown index{entry.getName(), columns[0], rowCount, table, *start.begin(), *end.begin(), {}};
  const auto rels = graph->getQueryRels();
  std::unordered_set<std::string> used;
  auto current = graph->getQueryNode(ends[0]);
  while (current->getUniqueName() != ends[1]) {
    std::shared_ptr<RelExpression> next;
    for (const auto& rel : rels) {
      if (used.contains(rel->getUniqueName())) continue;
      if (rel->getSrcNode()->getUniqueName() == current->getUniqueName() ||
          rel->getDstNode()->getUniqueName() == current->getUniqueName()) {
        if (next != nullptr) KEY_DECLINE;  // branching
        next = rel;
      }
    }
    if (next == nullptr || index.steps.size() >= 8) KEY_DECLINE;
    used.insert(next->getUniqueName());
    const bool forward = next->getSrcNode()->getUniqueName() == current->getUniqueName();
    current = forward ? next->getDstNode() : next->getSrcNode();
    auto step = stepOf(*next, forward, *current);
    if (!step || step->recursive || !functionalTraversal(next->getEntries(), forward, context)) KEY_DECLINE;
    index.steps.push_back(std::move(*step));
  }
  if (index.steps.empty() || used.size() != rels.size() ||
      graph->getNumQueryNodes() != index.steps.size() + 1) KEY_DECLINE;
  if (!context.useInternalCatalogEntry()) {
    if (cachedKeyPushdowns.size() >= 64) cachedKeyPushdowns.clear();
    cachedKeyPushdowns[cacheKey] = {visibleSchema(), index};
  }
  return index;
}

// Metadata-only pre-check, before any source is bound: one public column that
// projects a property named like the primary key of some node table.
bool projectsNodeKey(const FillIndexAuxInfo& info, main::ClientContext& context) {
  const auto& columns = info.getTargetColumns();
  const auto& infos = info.getIndexColumnInfos();
  const IndexColnumInfo* single = nullptr;
  for (size_t i = 0; i < columns.size(); ++i) {
    if (columns[i].starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX) ||
        columns[i].starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) continue;
    if (single != nullptr || i >= infos.size() || infos[i] == nullptr ||
        infos[i]->columnType != IndexColumnType::NODE_PROPERTY) return false;
    single = infos[i].get();
  }
  if (single == nullptr) return false;
  const auto tables = context.getCatalog()->getNodeTableEntries(context.getTransaction());
  return std::any_of(tables.begin(), tables.end(), [&](const auto* table) {
    return table->getPrimaryKeyName() == single->propertyName;
  });
}

struct PartGraphs {
  // Every pattern edge of the part's MATCH clauses with its clause index.
  std::vector<std::pair<idx_t, std::shared_ptr<RelExpression>>> rels;
  std::unordered_map<std::string, int> mentions;  // graphs mentioning a node
  std::unordered_map<std::string, std::set<idx_t>> clausesOf;  // clauses mentioning a node
};

PartGraphs partGraphs(const NormalizedQueryPart& part) {
  PartGraphs result;
  for (idx_t c = 0; c < part.getNumReadingClause(); ++c) {
    const auto* clause = part.getReadingClause(c);
    if (clause->getClauseType() != ClauseType::MATCH) continue;
    const auto* graphs = clause->constCast<BoundMatchClause>().getQueryGraphCollection();
    for (idx_t g = 0; g < graphs->getNumQueryGraphs(); ++g) {
      const auto* graph = graphs->getQueryGraph(g);
      for (const auto& node : graph->getQueryNodes()) {
        ++result.mentions[node->getUniqueName()];
        result.clausesOf[node->getUniqueName()].insert(c);
      }
      for (const auto& rel : graph->getQueryRels()) result.rels.emplace_back(c, rel);
    }
  }
  return result;
}

int degreeOf(const PartGraphs& graphs, const std::string& node) {
  return std::count_if(graphs.rels.begin(), graphs.rels.end(), [&](const auto& entry) {
    return entry.second->getSrcNode()->getUniqueName() == node ||
           entry.second->getDstNode()->getUniqueName() == node;
  });
}

// A cheap shape test before any FILL source is bound: some node is joined by
// two or more edges to nodes that have exactly two edges each.
bool hasSharedEndpointCandidate(const BoundRegularQuery& regular) {
  for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
    const auto& query = *regular.getSingleQuery(q);
    for (size_t p = 0; p < query.getNumQueryParts(); ++p) {
      const auto graphs = partGraphs(*query.getQueryPart(p));
      std::unordered_map<std::string, int> spokes;
      for (const auto& entry : graphs.rels) {
        const auto& rel = entry.second;
        const auto src = rel->getSrcNode()->getUniqueName();
        const auto dst = rel->getDstNode()->getUniqueName();
        if (degreeOf(graphs, src) == 2 && ++spokes[dst] >= 2) return true;
        if (degreeOf(graphs, dst) == 2 && ++spokes[src] >= 2) return true;
      }
    }
  }
  return false;
}

std::shared_ptr<Expression> nodeProperty(const std::shared_ptr<NodeExpression>& node,
                                         const KeyPushdown& index, const std::string& name) {
  if (node->hasPropertyExpression(name)) return node->getPropertyExpression(name);
  table_id_map_t<SingleLabelPropertyInfo> infos;
  infos.insert({index.table->getTableID(), SingleLabelPropertyInfo(true, false)});
  return std::make_shared<PropertyExpression>(index.table->getProperty(name).getType().copy(), name,
                                              node->getUniqueName(), node->getVariableName(),
                                              std::move(infos));
}

bool rewriteKeyQuery(NormalizedSingleQuery& query, const KeyPushdown& index, Binder& binder) {
  ScopedRouteInvocation routeInvocationScope;
  bool changed = false;
  std::unordered_set<std::string> earlier;  // names projected by earlier parts
  for (size_t p = 0; p < query.getNumQueryParts(); ++p) {
    auto* part = query.getQueryPartUnsafe(p);
    const auto remember = [&]() {
      if (!part->hasProjectionBody()) return;
      for (const auto& e : part->getProjectionBody()->getProjectionExpressions()) {
        earlier.insert(e->getUniqueName());
        for (const auto& name : collectDependentVarNamesForSubset(e)) earlier.insert(name);
      }
    };
    bool onlyMatches = !part->hasUpdatingClause() && part->hasProjectionBody();
    for (idx_t c = 0; c < part->getNumReadingClause() && onlyMatches; ++c)
      onlyMatches = part->getReadingClause(c)->getClauseType() == ClauseType::MATCH;
    if (!onlyMatches || !admitsQueryPart(p)) {
      remember();
      continue;
    }
    std::unordered_set<std::string> referenced;
    const auto reference = [&](const Expr& e) {
      if (e == nullptr) return;
      referenced.insert(e->getUniqueName());
      for (const auto& name : collectDependentVarNamesForSubset(e)) referenced.insert(name);
    };
    const auto* body = part->getProjectionBody();
    for (idx_t c = 0; c < part->getNumReadingClause(); ++c)
      reference(part->getReadingClause(c)->getPredicate());
    for (const auto& e : body->getProjectionExpressions()) reference(e);
    for (const auto& e : body->getGroupByExpressions()) reference(e);
    for (const auto& e : body->getOrderByExpressions()) reference(e);
    reference(part->getProjectionBodyPredicate());
    for (bool again = true; again;) {
      again = false;
      const auto graphs = partGraphs(*part);
      const auto open = [&](const std::string& node) {
        return !referenced.contains(node) && !earlier.contains(node);
      };
      for (const auto& [name, mentionCount] : graphs.mentions) {
        if (!open(name)) continue;
        std::shared_ptr<NodeExpression> end;
        std::vector<std::pair<idx_t, std::shared_ptr<RelExpression>>> incident;
        for (const auto& entry : graphs.rels) {
          const auto& rel = entry.second;
          for (const auto& node : {rel->getSrcNode(), rel->getDstNode()})
            if (node->getUniqueName() == name) end = node;
          if (rel->getSrcNode()->getUniqueName() == name || rel->getDstNode()->getUniqueName() == name)
            incident.push_back(entry);
        }
        if (end == nullptr || tablesOf(*end) != std::set<table_id_t>{index.endTable} ||
            incident.size() < 2 || static_cast<int>(incident.size()) < mentionCount) continue;
        bool mandatory = true;
        for (const auto c : graphs.clausesOf.at(name))
          mandatory = mandatory && mandatoryMatch(part->getReadingClause(c));
        if (!mandatory) continue;
        // Walk each edge at y back to the chain start.
        std::unordered_set<std::string> removedRels, removedNodes{name};
        std::vector<std::shared_ptr<NodeExpression>> starts;
        std::set<idx_t> clauses;
        bool ok = true;
        for (const auto& [clause, last] : incident) {
          auto current = end;
          auto rel = last;
          for (size_t s = index.steps.size(); s-- > 0 && ok;) {
            const auto& step = index.steps[s];
            const auto& from = step.forward ? rel->getSrcNode() : rel->getDstNode();
            const auto& to = step.forward ? rel->getDstNode() : rel->getSrcNode();
            const auto actual = stepOf(*rel, step.forward, *to);
            if (to->getUniqueName() != current->getUniqueName() || !actual || !(*actual == step) ||
                referenced.contains(rel->getUniqueName()) ||
                !removedRels.insert(rel->getUniqueName()).second) { ok = false; break; }
            clauses.insert(clause);
            current = from;
            if (s == 0) break;
            // An inner node joins exactly this chain's two edges.
            const auto inner = current->getUniqueName();
            if (!open(inner) || graphs.mentions.at(inner) != 1 || degreeOf(graphs, inner) != 2 ||
                !removedNodes.insert(inner).second) { ok = false; break; }
            std::shared_ptr<RelExpression> previous;
            for (const auto& other : graphs.rels)
              if (const auto& candidate = other.second; candidate != rel && (candidate->getSrcNode()->getUniqueName() == inner ||
                                       candidate->getDstNode()->getUniqueName() == inner)) previous = candidate;
            if (previous == nullptr) { ok = false; break; }
            rel = previous;
          }
          if (!ok || tablesOf(*current) != std::set<table_id_t>{index.startTable} ||
              current->getUniqueName() == name) { ok = false; break; }
          starts.push_back(current);
        }
        if (!ok) continue;
        if (!acceptRouteChoice(binder, "prepass.shared_endpoint_keys", "shared-endpoint:" + index.name + ":" + name))
          continue;
        // Rebuild each clause without the chains, keeping every start bound.
        for (const auto c : graphs.clausesOf.at(name)) clauses.insert(c);
        for (const auto c : clauses) {
          auto& match = part->getReadingClause(c)->cast<BoundMatchClause>();
          auto* collection = match.getQueryGraphCollectionUnsafe();
          std::vector<std::shared_ptr<NodeExpression>> nodes;
          std::vector<std::shared_ptr<RelExpression>> kept;
          for (idx_t g = 0; g < collection->getNumQueryGraphs(); ++g) {
            for (const auto& node : collection->getQueryGraph(g)->getQueryNodes())
              if (!removedNodes.contains(node->getUniqueName())) nodes.push_back(node);
            for (const auto& rel : collection->getQueryGraph(g)->getQueryRels())
              if (!removedRels.contains(rel->getUniqueName())) kept.push_back(rel);
          }
          QueryGraphCollection rebuilt;
          for (const auto& rel : kept) {
            QueryGraph graph;
            graph.addQueryNode(rel->getSrcNode());
            graph.addQueryNode(rel->getDstNode());
            graph.addQueryRel(rel);
            rebuilt.addAndMergeQueryGraphIfConnected(std::move(graph));
          }
          for (const auto& node : nodes) {
            if (rebuilt.contains(node->getUniqueName())) continue;
            QueryGraph graph;
            graph.addQueryNode(node);
            rebuilt.addAndMergeQueryGraphIfConnected(std::move(graph));
          }
          rebuilt.finalize();
          *collection = std::move(rebuilt);
        }
        // A clause left holding only nodes that an earlier mandatory clause
        // binds adds nothing but a re-scan and a join; drop it.
        std::unordered_set<std::string> bound;
        std::vector<idx_t> drop;
        for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
          const auto* reading = part->getReadingClause(c);
          const auto& match = reading->constCast<BoundMatchClause>();
          const auto nodes = match.getQueryGraphCollection()->getQueryNodes();
          if (clauses.contains(c) && match.getQueryGraphCollection()->getQueryRels().empty() &&
              !match.hasPredicate() && mandatoryMatch(reading) &&
              std::all_of(nodes.begin(), nodes.end(),
                          [&](const auto& node) { return bound.contains(node->getUniqueName()); })) {
            drop.push_back(c);
            continue;
          }
          if (mandatoryMatch(reading))
            for (const auto& node : nodes) bound.insert(node->getUniqueName());
        }
        for (auto it = drop.rbegin(); it != drop.rend(); ++it) part->removeReadingClause(*it);
        // The predicate filters the starts, so it goes to the first mandatory
        // clause after which every start is bound.
        idx_t targetIndex = part->getNumReadingClause() - 1;
        std::unordered_set<std::string> seen;
        for (idx_t c = 0; c < part->getNumReadingClause(); ++c) {
          const auto* reading = part->getReadingClause(c);
          if (!mandatoryMatch(reading)) continue;
          for (const auto& node : reading->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryNodes())
            seen.insert(node->getUniqueName());
          if (std::all_of(starts.begin(), starts.end(),
                          [&](const auto& start) { return seen.contains(start->getUniqueName()); })) {
            targetIndex = c;
            break;
          }
        }
        auto* expressions = binder.getExpressionBinder();
        auto zero = expressions->createLiteralExpression(Value(int64_t{0}));
        std::shared_ptr<Expression> predicate;
        const auto conjoin = [&](Expr e) {
          predicate = predicate == nullptr ? e : expressions->combineBooleanExpressions(ExpressionType::AND, predicate, e);
        };
        // One single-node filter: per-node filters on every start (e.g. all
        // three triangle vertices of LSQB Q3) make the planner give up the
        // pairwise pruning that the key equalities allow (5x slower at SF1).
        conjoin(expressions->bindComparisonExpression(ExpressionType::GREATER_THAN,
                                                      {nodeProperty(starts[0], index, index.rowCount), zero}));
        for (size_t i = 1; i < starts.size(); ++i)
          conjoin(expressions->bindComparisonExpression(ExpressionType::EQUALS,
              {nodeProperty(starts[0], index, index.column), nodeProperty(starts[i], index, index.column)}));
        for (size_t i = 1; i < starts.size(); ++i)
          conjoin(expressions->bindComparisonExpression(ExpressionType::EQUALS,
              {nodeProperty(starts[0], index, index.rowCount), nodeProperty(starts[i], index, index.rowCount)}));
        auto& target = part->getReadingClause(targetIndex)->cast<BoundMatchClause>();
        target.setPredicate(expressions->combineBooleanExpressions(ExpressionType::AND, target.getPredicate(), predicate));
        ++::neug::binder::committedIndexRewrites, LOG(INFO)
            << "Successfully applied shared endpoint key index: " << index.name
            << " (" << starts.size() << " chains, " << drop.size() << " clauses dropped, predicate on clause "
            << targetIndex << " of " << part->getNumReadingClause() << ")";
        changed = again = true;
        break;
      }
    }
    remember();
  }
  return changed;
}
// len(P_I) of every FILL index, by name (longest rewrite order).
std::unordered_map<std::string, size_t> indexPathLengths(main::ClientContext& context) {
  std::unordered_map<std::string, size_t> lengths;
  for (const auto* entry : context.getCatalog()->getExtendedIndexEntries(context.getTransaction()))
    if (const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo()))
      lengths.emplace(entry->getName(), fillIndexPathLength(*info));
  return lengths;
}
}  // namespace

static std::optional<std::vector<SubsetIndex>> proveSameAttributeIndexes(
    BoundStatement& statement, main::ClientContext& context, Binder* binder) {
  if (binder == nullptr || !binder->allowIndexRewrite() ||
      statement.getStatementType() != StatementType::QUERY) return std::nullopt;
  auto& regular = statement.cast<BoundRegularQuery>();
  if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery()) return std::nullopt;
  if (!hasDistinctMatchCandidate(regular) || !hasTwoAttributeValueProofs(regular)) return std::nullopt;
  auto entries = context.getCatalog()->getExtendedIndexEntries(context.getTransaction());
  std::sort(entries.begin(), entries.end(),
            [](const auto* a, const auto* b) { return a->getName() < b->getName(); });
  std::vector<SubsetIndex> indexes;
  for (const auto* entry : entries) {
    if (!entry->isLoaded() || context.getCatalog()->isExtendedIndexBuilding(entry->getName()))
      continue;
    const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo());
    if (info == nullptr) continue;
    try {
      if (auto index = proveIndex(*entry, *info, context)) {
        VLOG(2) << "Same-attribute edge index proved: " << index->name;
        indexes.push_back(std::move(*index));
      }
    } catch (const std::exception& e) {
      VLOG(2) << "Same-attribute edge index source not provable: " << entry->getName() << ": " << e.what();
    }
  }
  return indexes;
}

void rewriteSameAttributeEdges(BoundStatement& statement, main::ClientContext& context,
                               Binder* binder) {
  auto indexes = proveSameAttributeIndexes(statement, context, binder);
  if (!indexes) return;
  auto& regular = statement.cast<BoundRegularQuery>();
  for (const auto& index : *indexes)
    for (size_t q = 0; q < regular.getNumSingleQueries(); ++q)
      rewriteQuery(*regular.getSingleQueryUnsafe(q), index, *binder);
}

FillPrePassRoute prepareSameAttributeEdgesRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder) {
  auto indexes = proveSameAttributeIndexes(statement, context, binder);
  if (!indexes || indexes->empty()) return {};
  auto lengths = indexPathLengths(context);
  std::set<size_t> used;
  for (const auto& index : *indexes) used.insert(lengths.at(index.name));
  return FillPrePassRoute{[indexes = std::move(*indexes), lengths = std::move(lengths), binder](
             NormalizedSingleQuery& query) {
    for (const auto& index : indexes)
      if (admitsIndexLength(lengths.at(index.name))) rewriteQuery(query, index, *binder);
  }, std::move(used)};
}
}  // namespace neug::binder

namespace neug::binder {
static std::optional<std::vector<PathIndex>> proveDistinctEndpointPathIndexes(
    BoundStatement& statement, main::ClientContext& context, Binder* binder) {
  if (binder == nullptr || !binder->allowIndexRewrite() ||
      statement.getStatementType() != StatementType::QUERY) return std::nullopt;
  auto& regular = statement.cast<BoundRegularQuery>();
  if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery()) return std::nullopt;
  if (!hasDistinctMatchCandidate(regular)) return std::nullopt;
  auto entries = context.getCatalog()->getExtendedIndexEntries(context.getTransaction());
  std::sort(entries.begin(), entries.end(),
            [](const auto* a, const auto* b) { return a->getName() < b->getName(); });
  std::vector<PathIndex> indexes;
  for (const auto* entry : entries) {
    if (!entry->isLoaded() || context.getCatalog()->isExtendedIndexBuilding(entry->getName()))
      continue;
    const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo());
    if (info == nullptr) continue;
    try {
      if (auto index = provePath(*entry, *info, context)) {
        VLOG(2) << "Distinct endpoint path index proved: " << index->name;
        indexes.push_back(std::move(*index));
      }
    } catch (const std::exception& e) {
      VLOG(2) << "Distinct endpoint path source not provable: " << entry->getName() << ": " << e.what();
    }
  }
  return indexes;
}

void rewriteDistinctEndpointPaths(BoundStatement& statement, main::ClientContext& context,
                               Binder* binder) {
  auto indexes = proveDistinctEndpointPathIndexes(statement, context, binder);
  if (!indexes) return;
  auto& regular = statement.cast<BoundRegularQuery>();
  for (const auto& index : *indexes)
    for (size_t q = 0; q < regular.getNumSingleQueries(); ++q)
      rewritePathQuery(*regular.getSingleQueryUnsafe(q), index, *binder);
}

FillPrePassRoute prepareDistinctEndpointPathsRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder) {
  auto indexes = proveDistinctEndpointPathIndexes(statement, context, binder);
  if (!indexes || indexes->empty()) return {};
  auto lengths = indexPathLengths(context);
  std::set<size_t> used;
  for (const auto& index : *indexes) used.insert(lengths.at(index.name));
  return FillPrePassRoute{[indexes = std::move(*indexes), lengths = std::move(lengths), binder](
             NormalizedSingleQuery& query) {
    for (const auto& index : indexes)
      if (admitsIndexLength(lengths.at(index.name))) rewritePathQuery(query, index, *binder);
  }, std::move(used)};
}
}  // namespace neug::binder

namespace neug::binder {
static std::optional<std::vector<PartitionIndex>> provePartitionedCountIndexes(
    BoundStatement& statement, main::ClientContext& context, Binder* binder) {
  if (binder == nullptr || !binder->allowIndexRewrite() ||
      statement.getStatementType() != StatementType::QUERY) return std::nullopt;
  auto& regular = statement.cast<BoundRegularQuery>();
  if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery()) return std::nullopt;
  if (!hasPartitionedCountCandidate(regular)) return std::nullopt;
  auto entries = context.getCatalog()->getExtendedIndexEntries(context.getTransaction());
  std::sort(entries.begin(), entries.end(),
            [](const auto* a, const auto* b) { return a->getName() < b->getName(); });
  std::vector<const FillIndexAuxInfo*> infos;
  std::vector<const IndexCatalogEntry*> ready;
  for (const auto* entry : entries) {
    if (!entry->isLoaded() || context.getCatalog()->isExtendedIndexBuilding(entry->getName()))
      continue;
    if (const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo())) {
      infos.push_back(info);
      ready.push_back(entry);
    }
  }
  std::vector<PathIndex> paths;
  for (size_t i = 0; i < ready.size(); ++i) {
    try {
      if (auto path = provePath(*ready[i], *infos[i], context, 1)) paths.push_back(std::move(*path));
    } catch (const std::exception&) {}
  }
  std::vector<PartitionIndex> partitions;
  for (size_t i = 0; i < ready.size(); ++i) {
    try {
      if (auto index = provePartition(*ready[i], *infos[i], paths, context, *binder)) {
        VLOG(2) << "Partitioned distinct count index proved: " << index->name;
        partitions.push_back(std::move(*index));
      }
    } catch (const std::exception& e) {
      VLOG(2) << "Partitioned distinct count source not provable: " << ready[i]->getName() << ": " << e.what();
    }
  }
  return partitions;
}

void rewritePartitionedCounts(BoundStatement& statement, main::ClientContext& context,
                               Binder* binder) {
  auto partitions = provePartitionedCountIndexes(statement, context, binder);
  if (!partitions) return;
  auto& regular = statement.cast<BoundRegularQuery>();
  for (const auto& index : *partitions)
    for (size_t q = 0; q < regular.getNumSingleQueries(); ++q)
      rewritePartitionQuery(*regular.getSingleQueryUnsafe(q), index, context, *binder);
}

FillPrePassRoute preparePartitionedCountsRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder) {
  auto partitions = provePartitionedCountIndexes(statement, context, binder);
  if (!partitions || partitions->empty()) return {};
  auto lengths = indexPathLengths(context);
  std::set<size_t> used;
  for (const auto& index : *partitions) used.insert(lengths.at(index.name));
  return FillPrePassRoute{[partitions = std::move(*partitions), lengths = std::move(lengths), binder, &context](
             NormalizedSingleQuery& query) {
    for (const auto& index : partitions)
      if (admitsIndexLength(lengths.at(index.name))) rewritePartitionQuery(query, index, context, *binder);
  }, std::move(used)};
}
}  // namespace neug::binder

namespace neug::binder {
static std::optional<std::vector<KeyPushdown>> proveSharedEndpointKeyIndexes(
    BoundStatement& statement, main::ClientContext& context, Binder* binder) {
  if (binder == nullptr || !binder->allowIndexRewrite() ||
      statement.getStatementType() != StatementType::QUERY) return std::nullopt;
  auto& regular = statement.cast<BoundRegularQuery>();
  if (!regular.getPreQueryPart().empty() || regular.getPostSingleQuery()) return std::nullopt;
  if (!hasSharedEndpointCandidate(regular)) return std::nullopt;
  auto entries = context.getCatalog()->getExtendedIndexEntries(context.getTransaction());
  std::sort(entries.begin(), entries.end(),
            [](const auto* a, const auto* b) { return a->getName() < b->getName(); });
  std::vector<KeyPushdown> indexes;
  std::optional<std::string> schemaSnapshot;
  for (const auto* entry : entries) {
    if (!entry->isLoaded() || context.getCatalog()->isExtendedIndexBuilding(entry->getName()))
      continue;
    const auto* info = dynamic_cast<const FillIndexAuxInfo*>(&entry->getAuxInfo());
    if (info == nullptr || info->getFillType() != FillEntryType::NODE ||
        !projectsNodeKey(*info, context)) continue;
    try {
      if (auto index = proveKeyPushdown(*entry, *info, context, schemaSnapshot)) {
        VLOG(2) << "Shared endpoint key index proved: " << index->name;
        indexes.push_back(std::move(*index));
      }
    } catch (const std::exception& e) {
      VLOG(2) << "Shared endpoint key source not provable: " << entry->getName() << ": " << e.what();
    }
  }
  return indexes;
}

void rewriteSharedEndpointKeys(BoundStatement& statement, main::ClientContext& context,
                               Binder* binder) {
  auto indexes = proveSharedEndpointKeyIndexes(statement, context, binder);
  if (!indexes) return;
  auto& regular = statement.cast<BoundRegularQuery>();
  for (const auto& index : *indexes)
    for (size_t q = 0; q < regular.getNumSingleQueries(); ++q)
      rewriteKeyQuery(*regular.getSingleQueryUnsafe(q), index, *binder);
}

FillPrePassRoute prepareSharedEndpointKeysRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder) {
  auto indexes = proveSharedEndpointKeyIndexes(statement, context, binder);
  if (!indexes || indexes->empty()) return {};
  auto lengths = indexPathLengths(context);
  std::set<size_t> used;
  for (const auto& index : *indexes) used.insert(lengths.at(index.name));
  return FillPrePassRoute{[indexes = std::move(*indexes), lengths = std::move(lengths), binder](
             NormalizedSingleQuery& query) {
    for (const auto& index : indexes)
      if (admitsIndexLength(lengths.at(index.name))) rewriteKeyQuery(query, index, *binder);
  }, std::move(used)};
}

}  // namespace neug::binder
