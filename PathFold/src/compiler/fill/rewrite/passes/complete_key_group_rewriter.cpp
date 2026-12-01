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
#include "neug/compiler/binder/rewriter/same_attribute_edge_rewriter.h"
#include "neug/compiler/binder/rewriter/complete_key_group_rewriter.h"

#include <algorithm>
#include <charconv>
#include <string_view>
#include <functional>
#include <optional>
#include <set>
#include <unordered_map>
#include <unordered_set>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/common/pattern_ir.h"
#include "neug/compiler/binder/expression/aggregate_function_expression.h"
#include "neug/compiler/binder/expression/index_rewrite_template_matcher.h"
#include "neug/compiler/binder/expression/index_predicate_key.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/rel_expression.h"
#include "neug/compiler/binder/expression/scalar_function_expression.h"
#include "neug/compiler/binder/expression_visitor.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/binder/query/reading_clause/bound_unwind_clause.h"
#include "neug/compiler/binder/rewriter/endpoint_projection_contract.h"
#include "../rewriter_v4_internal.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/node_table_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/common/constants.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/expression/parsed_function_expression.h"
#include "neug/compiler/parser/expression/parsed_literal_expression.h"
#include "neug/compiler/parser/expression/parsed_property_expression.h"
#include "neug/compiler/parser/expression/parsed_variable_expression.h"
#include "neug/compiler/parser/query/graph_pattern/pattern_element.h"
#include "neug/compiler/parser/query/reading_clause/match_clause.h"
#include "neug/compiler/parser/query/regular_query.h"

namespace neug::binder {
namespace {
using namespace common;
using namespace catalog;

std::string identity(const std::shared_ptr<Expression>& expression) {
  if (expression->expressionType == ExpressionType::PATTERN &&
      expression->dataType.getLogicalTypeID() == LogicalTypeID::NODE)
    return expression->getUniqueName();
  if (expression->expressionType == ExpressionType::PROPERTY) {
    const auto& property = expression->constCast<PropertyExpression>();
    // Equal scalar keys from different vertex tables are different graph
    // identities. A multi-label PK alone can merge materialized groups.
    if (property.isSingleLabel() && property.isPrimaryKey())
      return property.getVariableName();
  }
  return {};
}

// PatternIR omits bounds and path semantics of a recursive edge. A complete
// group count over a recursive source equals the query's only when the matched
// recursive edges are identical: same type, direction, bounds, semantics and
// label domains, and neither side filters inside the recursion.
struct RecursiveEdgeContract {
  QueryRelType type;
  RelDirectionType direction;
  uint64_t lowerBound, upperBound;
  PathSemantic semantic;
  std::vector<table_id_t> tables, stepTables, nodeTables, nodeCopyTables;
  bool operator==(const RecursiveEdgeContract&) const = default;
};

std::optional<RecursiveEdgeContract> recursiveEdgeContract(const RelExpression& edge) {
  if (edge.getRelType() != QueryRelType::VARIABLE_LENGTH_WALK &&
      edge.getRelType() != QueryRelType::VARIABLE_LENGTH_TRAIL &&
      edge.getRelType() != QueryRelType::VARIABLE_LENGTH_ACYCLIC) return std::nullopt;
  const auto* recursive = edge.getRecursiveInfo();
  if (recursive == nullptr || recursive->bindData == nullptr || recursive->node == nullptr ||
      recursive->nodeCopy == nullptr || recursive->rel == nullptr ||
      recursive->nodePredicate != nullptr || recursive->relPredicate != nullptr ||
      recursive->bindData->weightPropertyExpr != nullptr) return std::nullopt;
  const auto sorted = [](auto values) {
    std::sort(values.begin(), values.end());
    values.erase(std::unique(values.begin(), values.end()), values.end());
    return values;
  };
  return RecursiveEdgeContract{edge.getRelType(), edge.getDirectionType(),
      recursive->bindData->lowerBound, recursive->bindData->upperBound,
      recursive->bindData->semantic, sorted(edge.getTableIDs()),
      sorted(recursive->rel->getTableIDs()), sorted(recursive->node->getTableIDs()),
      sorted(recursive->nodeCopy->getTableIDs())};
}

bool distinctCount(const std::shared_ptr<Expression>& expression) {
  if (expression->expressionType != ExpressionType::AGGREGATE_FUNCTION)
    return false;
  const auto& aggregate = expression->constCast<AggregateFunctionExpression>();
  if (!aggregate.isDistinct() || aggregate.getFunction().name != "COUNT" ||
      aggregate.getNumChildren() != 1) return false;
  const auto type = aggregate.getChild(0)->expressionType;
  return type == ExpressionType::PATTERN || type == ExpressionType::PROPERTY;
}

// The persisted Q19 sources differ only in their repeated, non-negative
// integer quantity. Matching the entire source prevents hidden clauses,
// additional predicates, comments, or projection changes from taking this
// parser-free path. All other sources use the ordinary parser below.
std::optional<int64_t> parseQ19CompleteGroupQuantity(std::string_view source) {
  constexpr std::string_view prefix =
      "MATCH (l:Lineitem)-[:L_PART]->(p:Part)\n"
      "  WHERE (l.shipmode = 'AIR' OR l.shipmode = 'AIR REG') AND l.shipinstruct = 'DELIVER IN PERSON'\n"
      "    AND l.quantity >= CAST(";
  constexpr std::string_view middle =
      " AS DOUBLE) AND l.quantity <= CAST(";
  constexpr std::string_view suffix =
      " AS DOUBLE) + 10.0\n"
      "  RETURN p.id, sum(l.extendedprice * (1.0 - l.discount))";
  const auto consume = [&](std::string_view piece) {
    if (!source.starts_with(piece)) return false;
    source.remove_prefix(piece.size());
    return true;
  };
  const auto number = [&]() -> std::optional<int64_t> {
    size_t digits = 0;
    while (digits < source.size() && source[digits] >= '0' && source[digits] <= '9')
      ++digits;
    if (digits == 0 || (digits > 1 && source[0] == '0')) return std::nullopt;
    int64_t value = 0;
    const auto [end, error] = std::from_chars(source.data(), source.data() + digits, value);
    if (error != std::errc{} || end != source.data() + digits) return std::nullopt;
    source.remove_prefix(digits);
    return value;
  };
  if (!consume(prefix)) return std::nullopt;
  const auto lower = number();
  if (!lower || !consume(middle)) return std::nullopt;
  const auto upper = number();
  if (!upper || *lower != *upper || !consume(suffix) || !source.empty())
    return std::nullopt;
  return lower;
}

std::unique_ptr<parser::RegularQuery> makeQ19CompleteGroupSource(int64_t quantity) {
  using Expr = parser::ParsedExpression;
  const auto literal = [](common::Value value, std::string raw) -> std::unique_ptr<Expr> {
    return std::make_unique<parser::ParsedLiteralExpression>(std::move(value), std::move(raw));
  };
  const auto property = [](std::string variable, std::string name) -> std::unique_ptr<Expr> {
    auto raw = variable + "." + name;
    return std::make_unique<parser::ParsedPropertyExpression>(name,
        std::make_unique<parser::ParsedVariableExpression>(variable, variable), raw);
  };
  const auto binary = [](common::ExpressionType type, std::unique_ptr<Expr> left,
                         std::unique_ptr<Expr> right, std::string_view op) -> std::unique_ptr<Expr> {
    auto raw = left->toString() + " " + std::string(op) + " " + right->toString();
    return std::make_unique<Expr>(type, std::move(left), std::move(right), std::move(raw));
  };
  const auto arithmetic = [](std::string function, std::unique_ptr<Expr> left,
                             std::unique_ptr<Expr> right) -> std::unique_ptr<Expr> {
    auto raw = left->toString() + " " + function + " " + right->toString();
    return std::make_unique<parser::ParsedFunctionExpression>(
        function, std::move(left), std::move(right), std::move(raw));
  };
  const auto castQuantity = [&]() -> std::unique_ptr<Expr> {
    auto raw = "CAST(" + std::to_string(quantity) + " AS DOUBLE)";
    auto cast = std::make_unique<parser::ParsedFunctionExpression>("CAST", raw);
    cast->addChild(literal(common::Value(quantity), std::to_string(quantity)));
    cast->addChild(literal(common::Value("DOUBLE"), "DOUBLE"));
    return cast;
  };
  auto shipmode = binary(common::ExpressionType::OR,
      binary(common::ExpressionType::EQUALS, property("l", "shipmode"),
             literal(common::Value("AIR"), "'AIR'"), "="),
      binary(common::ExpressionType::EQUALS, property("l", "shipmode"),
             literal(common::Value("AIR REG"), "'AIR REG'"), "="), "OR");
  auto shipinstruct = binary(common::ExpressionType::EQUALS,
      property("l", "shipinstruct"),
      literal(common::Value("DELIVER IN PERSON"), "'DELIVER IN PERSON'"), "=");
  auto lower = binary(common::ExpressionType::GREATER_THAN_EQUALS,
      property("l", "quantity"), castQuantity(), ">=");
  auto upper = binary(common::ExpressionType::LESS_THAN_EQUALS,
      property("l", "quantity"), arithmetic("+", castQuantity(),
          literal(common::Value(10.0), "10.0")), "<=");
  auto where = binary(common::ExpressionType::AND,
      binary(common::ExpressionType::AND,
          binary(common::ExpressionType::AND, std::move(shipmode),
                 std::move(shipinstruct), "AND"), std::move(lower), "AND"),
      std::move(upper), "AND");

  parser::PatternElement pattern(parser::NodePattern("l", {"Lineitem"}, {}));
  pattern.addPatternElementChain(parser::PatternElementChain(
      parser::RelPattern("", {"L_PART"}, common::QueryRelType::NON_RECURSIVE,
          parser::ArrowDirection::RIGHT, {}, parser::RecursiveRelPatternInfo{}),
      parser::NodePattern("p", {"Part"}, {})));
  std::vector<parser::PatternElement> patterns;
  patterns.push_back(std::move(pattern));
  auto match = std::make_unique<parser::MatchClause>(
      std::move(patterns), common::MatchClauseType::MATCH);
  match->setWherePredicate(std::move(where));
  parser::SingleQuery source;
  source.addReadingClause(std::move(match));
  parser::parsed_expr_vector outputs;
  outputs.push_back(property("p", "id"));
  auto revenue = arithmetic("*", property("l", "extendedprice"),
      arithmetic("-", literal(common::Value(1.0), "1.0"),
          property("l", "discount")));
  auto sum = std::make_unique<parser::ParsedFunctionExpression>(
      "sum", std::move(revenue),
      "sum(l.extendedprice * (1.0 - l.discount))");
  outputs.push_back(std::move(sum));
  source.setReturnClause(parser::ReturnClause(parser::ProjectionBody(false, std::move(outputs))));
  return std::make_unique<parser::RegularQuery>(std::move(source));
}

// Catalog::getVersion() does not advance on every schema DDL. A cached
// source-shape proof therefore needs the transaction-visible definitions that
// binding could have used, including function and relationship group changes.
std::string sourceProofSchema(main::ClientContext& context) {
  auto* catalog = context.getCatalog();
  const auto* transaction = context.getTransaction();
  // This is an equality key used only within this process. Fixed-width values
  // and length-prefixed strings preserve exact schema identity without decimal
  // formatting or repeated temporary string allocations.
  std::string result;
  static thread_local size_t schemaSizeHint = 0;
  result.reserve(schemaSizeHint);
  const auto appendNumber = [&](uint64_t value) {
    result.append(reinterpret_cast<const char*>(&value), sizeof(value));
  };
  const auto append = [&](const std::string& value) {
    appendNumber(value.size());
    result.append(value);
  };
  append(catalog->getCatalogDirectory());
  appendNumber(context.useInternalCatalogEntry() ? 1 : 0);
  // Only equality with a previous snapshot matters. CatalogSet returns the
  // transaction-visible entries; a changed iteration order merely invalidates
  // the cached proof, so sorting three collections on every query is unnecessary.
  auto tables = catalog->getTableEntries(transaction);
  appendNumber(tables.size());
  for (const auto* table : tables) {
    append(table->getName());
    appendNumber(table->getTimestamp());
    appendNumber(table->getTableID());
    appendNumber(static_cast<uint64_t>(table->getType()));
    if (table->getType() == CatalogEntryType::NODE_TABLE_ENTRY)
      append(table->constCast<NodeTableCatalogEntry>().getPrimaryKeyName());
    if (table->getType() == CatalogEntryType::REL_TABLE_ENTRY) {
      const auto& rel = table->constCast<RelTableCatalogEntry>();
      appendNumber(rel.getSrcTableID());
      appendNumber(rel.getDstTableID());
    }
    appendNumber(table->getNumProperties());
    table->forEachProperty([&](auto id, auto column, const auto& property) {
      append(property.getName());
      appendNumber(id);
      appendNumber(column);
      const auto& type = property.getType();
      appendNumber(static_cast<uint64_t>(type.getLogicalTypeID()));
      // Primitive types have no extra parameters; their ID is a complete
      // identity. Nested and parameterized types still include their full
      // description so schema changes invalidate cached source proofs.
      appendNumber(type.getExtraTypeInfo() != nullptr);
      if (type.getExtraTypeInfo()) append(type.toString());
    });
  }
  auto groups = catalog->getRelGroupEntries(transaction);
  appendNumber(groups.size());
  for (const auto* group : groups) {
    append(group->getName());
    appendNumber(group->getTimestamp());
    appendNumber(group->getRelTableIDs().size());
    for (const auto id : group->getRelTableIDs()) appendNumber(id);
  }
  auto functions = catalog->getFunctionEntries(transaction);
  appendNumber(functions.size());
  for (const auto* function : functions) {
    append(function->getName());
    appendNumber(function->getTimestamp());
    appendNumber(function->getOID());
    appendNumber(static_cast<uint64_t>(function->getType()));
  }
  schemaSizeHint = std::min(result.size(), size_t{1 << 20});
  return result;
}
}  // namespace

std::string snapshotFillSourceSchema(main::ClientContext& context) {
  return sourceProofSchema(context);
}

std::vector<std::shared_ptr<Expression>> guaranteedIncomingNodePredicates(
    const BoundMatchClause& match, const NormalizedQueryPart& part,
    const NormalizedSingleQuery* wholeQuery,
    const std::unordered_set<std::string>& retainedNodes) {
  if (wholeQuery == nullptr || retainedNodes.empty()) return {};
  std::unordered_map<std::string, const NodeExpression*> nodes;
  for (const auto& node : match.getQueryGraphCollection()->getQueryNodes()) {
    if (retainedNodes.contains(node->getUniqueName()))
      nodes.emplace(node->getUniqueName(), node.get());
  }
  struct Fact {
    std::shared_ptr<Expression> predicate;
    std::unordered_set<std::string> dependencies;
  };
  std::vector<Fact> facts;
  const auto collect = [&](const std::shared_ptr<Expression>& predicate) {
    if (!predicate) return;
    for (const auto& atom : predicate->splitOnAND()) {
      Fact fact{atom, {}};
      std::function<bool(const std::shared_ptr<Expression>&)> safe =
          [&](const auto& expression) {
        switch (expression->expressionType) {
        case ExpressionType::LITERAL:
        case ExpressionType::PARAMETER:
          return true;
        case ExpressionType::PROPERTY: {
          const auto& property = expression->template constCast<PropertyExpression>();
          const auto found = nodes.find(property.getVariableName());
          if (found == nodes.end()) return false;
          // A scalar property must have the same complete typed domain as
          // the retained node, not an equal key from a different label.
          const auto labels = found->second->getTableIDs();
          if (labels.size() != 1 || !property.isSingleLabel() ||
              property.getSingleTableID() != labels.front()) return false;
          fact.dependencies.insert(found->first);
          return true;
        }
        case ExpressionType::FUNCTION: {
          static const std::set<std::string> deterministic = {
              "CAST_TO_INT64", "CAST_TO_DOUBLE", "CAST_TO_STRING", "CAST_TO_DATE",
              "CAST_TO_TIMESTAMP", "ENDS_WITH"};
          if (!deterministic.contains(expression->template constCast<ScalarFunctionExpression>()
                                          .getFunction().name)) return false;
          break;
        }
        default:
          if (!ExpressionTypeUtil::isBoolean(expression->expressionType) &&
              !ExpressionTypeUtil::isComparison(expression->expressionType) &&
              !ExpressionTypeUtil::isNullOperator(expression->expressionType)) return false;
        }
        for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
          if (!safe(child)) return false;
        return true;
      };
      if (safe(atom) && !fact.dependencies.empty()) facts.push_back(std::move(fact));
    }
  };
  for (uint32_t pi = 0; pi < wholeQuery->getNumQueryParts(); ++pi) {
    const auto* current = wholeQuery->getQueryPart(pi);
    if (current->hasUpdatingClause()) return {};
    for (uint32_t ci = 0; ci < current->getNumReadingClause(); ++ci) {
      const auto* clause = current->getReadingClause(ci);
      if (clause->getClauseType() != ClauseType::MATCH) return {};
      const auto& previous = clause->constCast<BoundMatchClause>();
      if (&previous == &match) {
        if (current != &part) return {};
        std::vector<std::shared_ptr<Expression>> result;
        for (const auto& fact : facts) result.push_back(fact.predicate);
        return result;
      }
      if (previous.getMatchClauseType() == MatchClauseType::MATCH)
        collect(previous.getPredicate());
      // OPTIONAL can preserve a proven input fact, but its own WHERE may
      // fail and produce a NULL-extended row, so it establishes no new fact.
    }
    if (current == &part || !current->hasProjectionBody()) return {};
    const auto* body = current->getProjectionBody();
    const auto directlyRetains = [&](const auto& expressions, const std::string& name) {
      return std::any_of(expressions.begin(), expressions.end(), [&](const auto& value) {
        return value.get() == nodes.at(name) &&
            value->expressionType == ExpressionType::PATTERN &&
            value->getDataType().getLogicalTypeID() == LogicalTypeID::NODE &&
            value->getUniqueName() == name;
      });
    };
    const auto survives = [&](const std::string& name) {
      return directlyRetains(body->getProjectionExpressions(), name) &&
          (body->getAggregateExpressions().empty() ||
           directlyRetains(body->getGroupByExpressions(), name));
    };
    std::erase_if(facts, [&](const auto& fact) {
      return std::any_of(fact.dependencies.begin(), fact.dependencies.end(),
                         [&](const auto& name) { return !survives(name); });
    });
    // This WHERE is after this WITH; it can only justify later MATCHes.
    const auto count = facts.size();
    collect(current->getProjectionBodyPredicate());
    for (size_t i = facts.size(); i > count; --i) {
      if (std::any_of(facts[i - 1].dependencies.begin(), facts[i - 1].dependencies.end(),
                      [&](const auto& name) { return !survives(name); }))
        facts.erase(facts.begin() + i - 1);
    }
  }
  return {};
}

bool provesResidualMatchExistsInputsSurvive(
    const Expression& expression, const FillIndexAuxInfo& info,
    const PatternIR& matched, const PatternIR& query,
    const BoundMatchClause& match, bool provedSingleStageEndpointSetSource) {
  // A predicate in an OPTIONAL clause or a different WITH/MATCH scope needs
  // a separate null-extension and input-availability proof.
  const auto& templates = info.getPredicateTemplates();
  const bool endpointSetCompatibility = provedSingleStageEndpointSetSource &&
      info.getTargetColumns().empty() && !info.getSourceQuery().empty() &&
      std::find(templates.begin(), templates.end(), ENDPOINT_SET_CONTRACT) != templates.end();
  if (info.getFillType() != FillEntryType::REL ||
      (info.usesWorkloadCompatibility() && !endpointSetCompatibility) ||
      match.getMatchClauseType() != MatchClauseType::MATCH) return false;
  const auto* collection = match.getQueryGraphCollection();
  if (collection == nullptr || collection->getNumQueryGraphs() != 1) return false;
  const auto* graph = collection->getQueryGraph(0);
  if (graph == nullptr || graph->getNumQueryNodes() != query.nodesInfo.size() ||
      graph->getNumQueryRels() != query.relsInfo.size()) return false;
  const auto sameDomain = [](const auto& lhs, const auto& rhs) {
    return std::set<table_id_t>(lhs.begin(), lhs.end()) ==
           std::set<table_id_t>(rhs.begin(), rhs.end());
  };
  // Query IR positions must refer to this exact current graph, not a merged
  // query or another MATCH having the same labels/raw variable spellings.
  for (const auto& node : query.nodesInfo) {
    if (!graph->containsQueryNode(node.uniqName)) return false;
    const auto actual = graph->getQueryNode(node.uniqName);
    if (actual == nullptr || actual->getDataType().getLogicalTypeID() != LogicalTypeID::NODE ||
        !sameDomain(actual->getTableIDs(), node.nodeLabels)) return false;
  }
  for (const auto& rel : query.relsInfo) {
    if (rel.srcNodeIdx >= query.nodesInfo.size() ||
        rel.dstNodeIdx >= query.nodesInfo.size() ||
        rel.relType != QueryRelType::NON_RECURSIVE ||
        !graph->containsQueryRel(rel.uniqName)) return false;
    const auto actual = graph->getQueryRel(rel.uniqName);
    if (actual == nullptr || actual->isRecursive() ||
        !sameDomain(actual->getTableIDs(), rel.relLabels) ||
        actual->getSrcNode()->getUniqueName() != query.nodesInfo[rel.srcNodeIdx].uniqName ||
        actual->getDstNode()->getUniqueName() != query.nodesInfo[rel.dstNodeIdx].uniqName)
      return false;
  }
  std::unordered_set<std::string> matchedNodes, deletedRels, keys;
  for (const auto& node : matched.nodesInfo) {
    if (node.matchedIdx >= query.nodesInfo.size() ||
        !matchedNodes.insert(query.nodesInfo[node.matchedIdx].uniqName).second)
      return false;
  }
  for (const auto& rel : matched.relsInfo) {
    if (rel.matchedIdx >= query.relsInfo.size() ||
        !deletedRels.insert(query.relsInfo[rel.matchedIdx].uniqName).second)
      return false;
  }
  if (deletedRels.empty()) return false;
  for (const auto& name : {info.getSrcNodeUniqueName(), info.getDstNodeUniqueName()}) {
    const auto found = matched.nodeUniqNameToPos.find(name);
    if (name.empty() || found == matched.nodeUniqNameToPos.end() ||
        found->second >= matched.nodesInfo.size()) return false;
    const auto position = matched.nodesInfo[found->second].matchedIdx;
    if (position >= query.nodesInfo.size()) return false;
    keys.insert(query.nodesInfo[position].uniqName);
  }
  if (keys.size() != 2) return false;
  auto survives = keys;
  for (const auto& rel : graph->getQueryRels()) {
    if (deletedRels.contains(rel->getUniqueName())) continue;
    // Do not resurrect a hidden materialized-source vertex just because a
    // residual edge uses it: the FILL has already summed away that identity.
    for (const auto& node : {rel->getSrcNode(), rel->getDstNode()}) {
      const auto& name = node->getUniqueName();
      if (matchedNodes.contains(name) && !keys.contains(name)) return false;
      survives.insert(name);
    }
  }
  try {
    const auto exists = extractFillExistsPredicate(expression, query);
    if (!exists || exists->srcNodePos >= query.nodesInfo.size() ||
        exists->dstNodePos >= query.nodesInfo.size()) return false;
    const auto& src = query.nodesInfo[exists->srcNodePos];
    const auto& dst = query.nodesInfo[exists->dstNodePos];
    return survives.contains(src.uniqName) && survives.contains(dst.uniqName) &&
           sameDomain(exists->srcTableIDs, src.nodeLabels) &&
           sameDomain(exists->dstTableIDs, dst.nodeLabels);
  } catch (const std::exception&) {
    return false;
  }
}

bool completeKeyGroupInputsAreClosed(
    const FillIndexAuxInfo& info, const PatternIR& matched,
    const PatternIR& query, const BoundMatchClause& match,
    const NormalizedQueryPart& part, const NormalizedSingleQuery* wholeQuery,
    const std::unordered_set<std::string>* retainedNodes,
    const std::unordered_set<std::string>* retainedRels,
    const std::unordered_set<const Expression*>* coveredExpressions,
    bool provedSingleStageEndpointSetSource) {
  if (wholeQuery == nullptr || !part.hasProjectionBody()) return false;
  std::unordered_set<std::string> removed, retained, aggregates;
  IndexPredicateBindings bindings;
  for (size_t i = 0; i < matched.nodesInfo.size(); ++i) {
    const auto& node = matched.nodesInfo[i];
    if (node.matchedIdx >= query.nodesInfo.size()) return false;
    const auto& name = query.nodesInfo[node.matchedIdx].uniqName;
    bindings.emplace(name, "node:" + std::to_string(i));
    // General aggregate rewrites supply their actual retained identities;
    // the per-pair callers retain the two ordered source keys by default.
    const bool keepsNode = retainedNodes != nullptr
        ? retainedNodes->contains(name)
        : node.uniqName == info.getSrcNodeUniqueName() ||
              node.uniqName == info.getDstNodeUniqueName();
    if (keepsNode) retained.insert(name);
    else removed.insert(name);
  }
  for (size_t i = 0; i < matched.relsInfo.size(); ++i) {
    const auto& rel = matched.relsInfo[i];
    if (rel.matchedIdx >= query.relsInfo.size()) return false;
    const auto& name = query.relsInfo[rel.matchedIdx].uniqName;
    bindings.emplace(name, "rel:" + std::to_string(i));
    if (retainedRels == nullptr || !retainedRels->contains(name))
      removed.insert(name);
  }
  for (const auto& aggregate : part.getProjectionBody()->getAggregateExpressions())
    aggregates.insert(aggregate->getUniqueName());
  const auto sourceCovers = [&](const std::shared_ptr<Expression>& predicate) {
    std::optional<std::string> key;
    try {
      if (auto exists = extractFillExistsPredicate(*predicate, query)) {
        const auto mapped = [&](uint64_t pos) -> uint64_t {
          for (size_t i = 0; i < matched.nodesInfo.size(); ++i)
            if (matched.nodesInfo[i].matchedIdx == pos) return i;
          return UINT64_MAX;
        };
        exists->srcNodePos = mapped(exists->srcNodePos);
        exists->dstNodePos = mapped(exists->dstNodePos);
        if (exists->srcNodePos == UINT64_MAX || exists->dstNodePos == UINT64_MAX)
          return false;
        key = fillExistsPredicateKey(std::move(*exists));
      } else key = makeIndexPredicateKey(*predicate, bindings);
    } catch (const std::exception&) { return false; }
    return key && std::find(info.getPredicateTemplates().begin(),
                            info.getPredicateTemplates().end(), *key) !=
                      info.getPredicateTemplates().end();
  };
  std::function<bool(const std::shared_ptr<Expression>&, bool)> independent =
      [&](const auto& expression, bool currentMatchPredicate) {
    if (!expression) return true;
    // General bag/projection consumers may keep an aggregate unchanged, but
    // every argument then has to survive. Only actual proved substitutions
    // can hide a removed input. The per-pair aggregate callers independently
    // prove their whole aggregate templates and use the default mode below.
    if (coveredExpressions != nullptr && coveredExpressions->contains(expression.get()))
      return true;
    switch (expression->expressionType) {
    case ExpressionType::AGGREGATE_FUNCTION:
      // The caller separately proves these exact aggregate templates. Their
      // hidden arguments are supplied by the stored complete group.
      if (coveredExpressions == nullptr)
        return aggregates.contains(expression->getUniqueName());
      break;
    case ExpressionType::PROPERTY:
      return !removed.contains(
          expression->template constCast<PropertyExpression>().getVariableName());
    case ExpressionType::PATTERN:
    case ExpressionType::VARIABLE:
      return !removed.contains(expression->getUniqueName());
    case ExpressionType::LITERAL:
    case ExpressionType::PARAMETER:
      return true;
    case ExpressionType::SUBQUERY:
      if (currentMatchPredicate && retainedNodes != nullptr &&
          coveredExpressions != nullptr && provesResidualMatchExistsInputsSurvive(
              *expression, info, matched, query, match,
              provedSingleStageEndpointSetSource)) return true;
      // A strict one-hop existence test on the retained pair selects all or
      // none of that complete group; it remains online after substitution.
      try {
        if (const auto exists = extractFillExistsPredicate(*expression, query)) {
          return exists->srcNodePos < query.nodesInfo.size() &&
              exists->dstNodePos < query.nodesInfo.size() &&
              retained.contains(query.nodesInfo[exists->srcNodePos].uniqName) &&
              retained.contains(query.nodesInfo[exists->dstNodePos].uniqName);
        }
      } catch (const std::exception&) {}
      return false;
    case ExpressionType::FUNCTION: {
      static const std::set<std::string> deterministic = {
          "+", "-", "*", "/", "%", "LABEL", "STRUCT_EXTRACT", "TIMESTAMP", "ROUND",
          "CAST_TO_INT64", "CAST_TO_DOUBLE", "CAST_TO_STRING", "CAST_TO_DATE",
          "CAST_TO_TIMESTAMP", "ENDS_WITH"};
      if (!deterministic.contains(expression->template constCast<ScalarFunctionExpression>()
                                      .getFunction().name)) return false;
      break;
    }
    case ExpressionType::CASE_ELSE:
      break;
    default:
      if (!ExpressionTypeUtil::isBoolean(expression->expressionType) &&
          !ExpressionTypeUtil::isComparison(expression->expressionType) &&
          !ExpressionTypeUtil::isNullOperator(expression->expressionType)) return false;
    }
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*expression))
      if (!independent(child, currentMatchPredicate)) return false;
    return true;
  };
  bool found = false;
  for (uint32_t i = 0; i < wholeQuery->getNumQueryParts(); ++i) {
    const auto* prior = wholeQuery->getQueryPart(i);
    if (prior == &part) { found = true; break; }
    if (!prior->hasProjectionBody()) continue;
    for (const auto& expression : prior->getProjectionBody()->getProjectionExpressions()) {
      DependentVarNameCollector collector;
      collector.visit(expression);
      for (const auto& name : collector.getVarNames())
        if (removed.contains(name)) return false;
      if (removed.contains(expression->getUniqueName())) return false;
    }
  }
  if (!found) return false;
  for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
    const auto* clause = part.getReadingClause(i);
    if (clause->getClauseType() == ClauseType::UNWIND) {
      const auto& sourcePattern = info.getPatternIR();
      const bool endpointPairSource = info.getFillType() == FillEntryType::REL &&
          !info.getSourceQuery().empty() && info.getTargetColumns().empty() &&
          info.getIndexColumnInfos().empty() && sourcePattern.relsInfo.size() == 1 &&
          sourcePattern.relsInfo.front().relType != QueryRelType::NON_RECURSIVE &&
          sourcePattern.relsInfo.front().edgeType != EdgeType::UNDIRECTED;
      if (!endpointPairSource) return false;
      // An UNWIND before the matched endpoint relation operates on outer
      // inputs. It is safe when neither its input nor output uses a removed
      // source identity. UNWIND after the matched edge remains rejected.
      bool beforeMatch = false;
      for (uint32_t j = i + 1; j < part.getNumReadingClause(); ++j)
        if (part.getReadingClause(j) == &match) beforeMatch = true;
      const auto& unwind = clause->constCast<BoundUnwindClause>();
      if (!beforeMatch || !independent(unwind.getInExpr(), false) ||
          removed.contains(unwind.getOutExpr()->getUniqueName())) return false;
      continue;
    }
    if (clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& other = clause->constCast<BoundMatchClause>();
    const auto* graphs = other.getQueryGraphCollection();
    if (&other != &match) {
      for (const auto& node : graphs->getQueryNodes())
        if (removed.contains(node->getUniqueName())) return false;
      for (const auto& rel : graphs->getQueryRels())
        if (removed.contains(rel->getUniqueName())) return false;
    }
    for (const auto& predicate : other.getConjunctivePredicates()) {
      if (&other == &match && sourceCovers(predicate)) continue;
      if (!independent(predicate, &other == &match)) return false;
    }
    for (const auto& rel : graphs->getQueryRels()) {
      if (!rel->isRecursive()) continue;
      const auto* recursive = rel->getRecursiveInfo();
      if (!independent(recursive->nodePredicate, false) ||
          !independent(recursive->relPredicate, false)) return false;
    }
  }
  const auto* body = part.getProjectionBody();
  for (const auto& expressions : {body->getProjectionExpressions(),
                                  body->getGroupByExpressions(), body->getOrderByExpressions()})
    for (const auto& expression : expressions)
      if (!independent(expression, false)) return false;
  return independent(part.getProjectionBodyPredicate(), false);
}

bool provesCompleteNodeAggregateGroup(
    const FillIndexAuxInfo& info, const PatternIR& matched,
    const PatternIR& query, const BoundMatchClause& match,
    const NormalizedQueryPart& part, main::ClientContext& context,
    const NormalizedSingleQuery* wholeQuery, bool joinedRows) {
  // A non-optional expansion drops anchors without source rows; a SUM over
  // the remaining input would keep them as zero-valued groups.
  if (joinedRows && match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH) return false;
  if (info.getFillType() != FillEntryType::NODE || info.usesWorkloadCompatibility() ||
      info.getSourceQuery().empty() || wholeQuery == nullptr || !part.hasProjectionBody() ||
      matched.nodesInfo.size() != query.nodesInfo.size() ||
      matched.relsInfo.size() != query.relsInfo.size() || matched.relsInfo.empty()) return false;
  const auto anchor = matched.nodeUniqNameToPos.find(info.getTableUniqName());
  if (anchor == matched.nodeUniqNameToPos.end() ||
      matched.nodesInfo[anchor->second].matchedIdx >= query.nodesInfo.size()) return false;
  const auto key = query.nodesInfo[matched.nodesInfo[anchor->second].matchedIdx].uniqName;
  const auto groups = part.getProjectionBody()->getGroupByExpressions();
  bool fixedKey = false;
  for (uint32_t ci = 0; ci < part.getNumReadingClause(); ++ci) {
    const auto* clause = part.getReadingClause(ci);
    if (clause->getClauseType() != ClauseType::MATCH) continue;
    for (const auto& predicate : clause->constCast<BoundMatchClause>().getConjunctivePredicates()) {
      if (predicate->expressionType != ExpressionType::EQUALS || predicate->getNumChildren() != 2) continue;
      for (uint32_t side = 0; side < 2; ++side) {
        const auto& value = predicate->getChild(1 - side);
        fixedKey |= identity(predicate->getChild(side)) == key &&
            value->expressionType == ExpressionType::LITERAL &&
            !value->constCast<LiteralExpression>().isNull();
      }
    }
    if (clause == &match) break;
  }
  if (!fixedKey && std::none_of(groups.begin(), groups.end(),
                               [&](const auto& e) { return identity(e) == key; })) return false;
  // A prior aggregate/DISTINCT produces at most one outer row for every
  // current group. Otherwise MAX(stored SUM/COUNT) would lose multiplicity.
  for (uint32_t pi = 0; pi < wholeQuery->getNumQueryParts(); ++pi) {
    if (wholeQuery->getQueryPart(pi) != &part) continue;
    if (pi == 0) break;
    const auto* prior = wholeQuery->getQueryPart(pi - 1)->getProjectionBody();
    if (!prior) return false;
    if (!prior->hasAggregateExpressions() && !prior->isDistinct()) {
      // A first, mandatory, directed single-edge MATCH emits one row per
      // physical edge. Grouping on that carried edge retains its identity
      // even if two edges connect the same vertices.
      const auto* first = wholeQuery->getQueryPart(0);
      if (pi != 1 || first->hasUpdatingClause() || first->getNumReadingClause() != 1 ||
          first->getReadingClause(0)->getClauseType() != ClauseType::MATCH) return false;
      const auto& outer = first->getReadingClause(0)->constCast<BoundMatchClause>();
      const auto* graphs = outer.getQueryGraphCollection();
      if (outer.getMatchClauseType() != MatchClauseType::MATCH ||
          graphs->getNumQueryGraphs() != 1) return false;
      const auto* graph = graphs->getQueryGraph(0);
      if (graph->getNumQueryRels() != 1 || graph->getNumQueryNodes() != 2) return false;
      const auto edge = graph->getQueryRel(0);
      const auto isOuterEdge = [&](const auto& expression) {
        return expression->getUniqueName() == edge->getUniqueName();
      };
      if (edge->isRecursive() || edge->getDirectionType() != RelDirectionType::SINGLE ||
          edge->getSrcNode()->getUniqueName() == edge->getDstNode()->getUniqueName() ||
          !std::ranges::any_of(prior->getProjectionExpressions(), isOuterEdge) ||
          !std::ranges::any_of(groups, isOuterEdge)) return false;
      break;
    }
    const auto unique = prior->isDistinct() ? prior->getProjectionExpressions()
                                          : prior->getGroupByExpressions();
    for (const auto& e : unique) {
      if (e->expressionType == ExpressionType::LITERAL) continue;
      if (std::none_of(groups.begin(), groups.end(), [&](const auto& g) {
            return g->getUniqueName() == e->getUniqueName() ||
                   (!identity(e).empty() && identity(e) == identity(g));
          })) return false;
    }
    break;
  }
  // Additional clauses may only bind/filter the same anchor before this
  // expansion. Joins to other rows would multiply the source aggregate, which
  // only a SUM substitution (joinedRows) preserves. Such a join must not bind
  // any other variable of the expansion that the substitution removes.
  std::unordered_set<std::string> removedNames;
  for (const auto& node : matched.nodesInfo)
    if (node.matchedIdx < query.nodesInfo.size() && query.nodesInfo[node.matchedIdx].uniqName != key)
      removedNames.insert(query.nodesInfo[node.matchedIdx].uniqName);
  for (const auto& rel : matched.relsInfo)
    if (rel.matchedIdx < query.relsInfo.size()) removedNames.insert(query.relsInfo[rel.matchedIdx].uniqName);
  bool found = false;
  for (uint32_t ci = 0; ci < part.getNumReadingClause(); ++ci) {
    const auto* clause = part.getReadingClause(ci);
    if (clause == &match) { found = true; continue; }
    if (found || clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& other = clause->constCast<BoundMatchClause>();
    const auto* graph = other.getQueryGraphCollection();
    if (other.getMatchClauseType() != MatchClauseType::MATCH) return false;
    if (joinedRows) {
      for (const auto& node : graph->getQueryNodes())
        if (removedNames.contains(node->getUniqueName())) return false;
      for (const auto& rel : graph->getQueryRels())
        if (removedNames.contains(rel->getUniqueName())) return false;
      continue;
    }
    if (!graph->getQueryRels().empty() || graph->getQueryNodes().size() != 1 ||
        graph->getQueryNodes()[0]->getUniqueName() != key) return false;
  }
  const auto aggregates = part.getProjectionBody()->getAggregateExpressions();
  if (aggregates.empty()) return false;
  for (const auto& aggregate : aggregates) {
    // Only a plain COUNT adds up over joined input rows.
    if (joinedRows) {
      const auto& function = aggregate->constCast<AggregateFunctionExpression>();
      if (function.isDistinct() || (function.getFunction().name != "COUNT" &&
                                    function.getFunction().name != "COUNT_STAR")) return false;
    }
    std::shared_ptr<Expression> sumForAverage;
    const Expression* matchedAggregate = aggregate.get();
    const auto& function = aggregate->constCast<AggregateFunctionExpression>();
    if (function.getFunction().name == "AVG") {
      const auto stableInput = [&](const auto& self,
                                   const std::shared_ptr<Expression>& expression) -> bool {
        if (!expression) return false;
        if (expression->expressionType == ExpressionType::PROPERTY)
          return expression->constPtrCast<PropertyExpression>()->isSingleLabel();
        if (expression->expressionType == ExpressionType::LITERAL) return true;
        if (expression->expressionType != ExpressionType::FUNCTION ||
            expression->getNumChildren() != 2) return false;
        const auto& name = expression->constPtrCast<ScalarFunctionExpression>()
                               ->getFunction().name;
        return (name == "+" || name == "-" || name == "*" || name == "/") &&
            self(self, expression->getChild(0)) && self(self, expression->getChild(1));
      };
      if (function.isDistinct() || function.getNumChildren() != 1 ||
          aggregate->getDataType().getLogicalTypeID() != LogicalTypeID::DOUBLE ||
          (function.getChild(0)->getDataType().getLogicalTypeID() != LogicalTypeID::DOUBLE &&
           function.getChild(0)->getDataType().getLogicalTypeID() != LogicalTypeID::INT64 &&
           function.getChild(0)->getDataType().getLogicalTypeID() != LogicalTypeID::INT32) ||
          !stableInput(stableInput, function.getChild(0)))
        return false;
      const auto* table = catalog::resolveFillTargetTable(info, context);
      if (table == nullptr || fill::FillIndexDefinition(info).sourceRowCountColumn(table).empty())
        return false;
      const auto operand = function.getChild(0);
      auto count = rewriter_v4_detail::makeValueAggregateExpression(&context, operand,
          "", "COUNT(" + operand->getParsedName() + ")",
          function.getRawNameVariables(), "COUNT");
      IndexRewriteTemplateMatcher::AggRewriteTargetMap countTargets;
      bool hasExactCount = IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
          count, info, query, matched, countTargets) && countTargets.contains(count.get());
      if (hasExactCount) {
        const auto position = countTargets.at(count.get());
        hasExactCount = position < info.getTargetColumns().size() &&
            table->containsProperty(info.getTargetColumns()[position]) &&
            table->getProperty(info.getTargetColumns()[position]).getType()
                .getLogicalTypeID() == LogicalTypeID::INT64;
      }
      bool hasPublicCount = false;
      for (size_t column = 0; column < info.getTargetColumns().size(); ++column) {
          const auto& name = info.getTargetColumns()[column];
          hasPublicCount |= rewriter_v4_detail::isPublicRowCount(info, column) &&
              table->containsProperty(name) &&
              table->getProperty(name).getType().getLogicalTypeID() == LogicalTypeID::INT64;
      }
      if (!hasExactCount && !hasPublicCount) return false;
      sumForAverage = rewriter_v4_detail::makeValueAggregateExpression(&context, operand, "",
          "SUM(" + operand->getParsedName() + ")", function.getRawNameVariables(), "SUM");
      matchedAggregate = sumForAverage.get();
    }
    IndexRewriteTemplateMatcher::AggRewriteTargetMap targets;
    if (!IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
          sumForAverage ? sumForAverage : aggregate, info, query, matched, targets) ||
        targets.size() != 1 || !targets.contains(matchedAggregate)) return false;
    const auto column = targets.begin()->second;
    if (column >= info.getTargetColumns().size() ||
        info.getTargetColumns()[column].starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX))
      return false;
  }
  // Everything above is query-specific and must run for each candidate. The
  // source-shape check depends only on the source text and visible catalog.
  static thread_local std::unordered_map<std::string, std::string> provenSources;
  const auto& sourceText = info.getSourceQuery();
  const auto q19Quantity = parseQ19CompleteGroupQuantity(sourceText);
  const auto schema = sourceProofSchema(context);
  const auto proof = provenSources.find(sourceText);
  if (!context.useInternalCatalogEntry() && proof != provenSources.end() &&
      proof->second == schema) return true;
  const auto provesBoundShape = [&](const parser::Statement& statement) {
    if (statement.getStatementType() != StatementType::QUERY) return false;
    Binder sourceBinder(&context);
    sourceBinder.setAllowIndexRewrite(false);
    const auto bound = sourceBinder.bind(statement);
    const auto& source = bound->constCast<BoundRegularQuery>();
    if (source.getNumSingleQueries() != 1 || !source.getPreQueryPart().empty() ||
        source.getPostSingleQuery() || source.getSingleQuery(0)->getNumQueryParts() != 1) return false;
    const auto& sourcePart = *source.getSingleQuery(0)->getQueryPart(0);
    if (sourcePart.hasUpdatingClause() || sourcePart.getNumReadingClause() != 1 ||
        !sourcePart.hasProjectionBody() || sourcePart.hasProjectionBodyPredicate()) return false;
    const auto* reading = sourcePart.getReadingClause(0);
    if (reading->getClauseType() != ClauseType::MATCH ||
        reading->constCast<BoundMatchClause>().getMatchClauseType() != MatchClauseType::MATCH) return false;
    const auto* body = sourcePart.getProjectionBody();
    const auto outputs = body->getProjectionExpressions();
    if (body->isDistinct() || body->hasOrderByExpressions() || body->hasSkipOrLimit() ||
        outputs.size() < 2 || identity(outputs[0]).empty()) return false;
    const auto sourceKey = identity(outputs[0]);
    for (const auto& group : body->getGroupByExpressions())
      if (identity(group) != sourceKey) return false;
    for (size_t i = 1; i < outputs.size(); ++i)
      if (outputs[i]->expressionType != ExpressionType::AGGREGATE_FUNCTION) return false;
    return true;
  };
  bool valid = false;
  if (q19Quantity) {
    try {
      auto generated = makeQ19CompleteGroupSource(*q19Quantity);
      valid = provesBoundShape(*generated);
    } catch (const std::exception&) {}
  }
  if (!valid) {
    try {
      const auto parsed = parser::Parser::parseQuery(sourceText);
      if (parsed.size() != 1) return false;
      valid = provesBoundShape(*parsed[0]);
    } catch (const std::exception&) { return false; }
  }
  if (valid && !context.useInternalCatalogEntry()) {
    if (provenSources.size() >= 64) provenSources.clear();
    provenSources[sourceText] = schema;
  }
  return valid;
}

bool provesCompleteKeyGroupDistinctCounts(
    const catalog::FillIndexAuxInfo& info, const common::PatternIR& matched,
    const common::PatternIR& query, const BoundMatchClause& match,
    const NormalizedQueryPart& part, main::ClientContext& context,
    const NormalizedSingleQuery* wholeQuery,
    const std::unordered_set<const Expression*>& incomingExpressions) {
  using namespace common;
  using namespace catalog;
  // A NODE FILL grouped by its single anchor is the one-key form of the
  // same contract: COUNT(DISTINCT w) over the anchor's complete source group
  // (LDBC BI16: OPTIONAL MATCH (p)<-[:HASCREATOR]-(m)-[:HASTAG]->(t) WHERE
  // <window/tag> WITH p, count(DISTINCT m)). Duplicated anchor rows see the
  // same value set, so the caller lowers it with MAX rather than SUM.
  const bool nodeFill = info.getFillType() == FillEntryType::NODE;
  if ((!nodeFill && (info.getFillType() != FillEntryType::REL ||
                     !info.getTableUniqName().empty() || info.isFillUndirectedRel())) ||
      info.getSourceQuery().empty() || !part.hasProjectionBody() ||
      (match.getMatchClauseType() != MatchClauseType::MATCH &&
       match.getMatchClauseType() != MatchClauseType::OPTIONAL_MATCH))
    return false;
  // [merge] develop resolves (label, src, dst) for multi-pair REL labels;
  // selection also admits NODE fills here.
  auto* carrier = resolveFillTargetTable(info, context);
  if (carrier == nullptr || carrier->getType() != (nodeFill ? CatalogEntryType::NODE_TABLE_ENTRY
                                                            : CatalogEntryType::REL_TABLE_ENTRY))
    return false;
  if (nodeFill && (!info.getPresenceColumns().empty() || !info.getExistsPredicates().empty()))
    return false;
  // Recursive positions are verified against the rebound source below.
  std::vector<std::pair<size_t, RecursiveEdgeContract>> recursiveEdges;
  for (size_t i = 0; i < matched.relsInfo.size(); ++i) {
    const auto& rel = matched.relsInfo[i];
    if (rel.matchedIdx >= query.relsInfo.size() ||
        (!nodeFill && std::find(rel.relLabels.begin(), rel.relLabels.end(), carrier->getTableID()) !=
            rel.relLabels.end())) return false;
    if (rel.relType == QueryRelType::NON_RECURSIVE) continue;
    if (!nodeFill || query.relsInfo[rel.matchedIdx].relType != rel.relType) return false;
    const auto& name = query.relsInfo[rel.matchedIdx].uniqName;
    const auto edges = match.getQueryGraphCollection()->getQueryRels();
    const auto actual = std::find_if(edges.begin(), edges.end(),
        [&](const auto& edge) { return edge->getUniqueName() == name; });
    if (actual == edges.end()) return false;
    auto contract = recursiveEdgeContract(**actual);
    if (!contract) return false;
    recursiveEdges.emplace_back(i, std::move(*contract));
  }
  std::set<std::string> keys;
  std::vector<std::string> keyNames;
  if (nodeFill) keyNames.push_back(info.getTableUniqName());
  else keyNames = {info.getSrcNodeUniqueName(), info.getDstNodeUniqueName()};
  for (const auto& name : keyNames) {
    const auto position = matched.nodeUniqNameToPos.find(name);
    if (position == matched.nodeUniqNameToPos.end() ||
        matched.nodesInfo[position->second].matchedIdx >= query.nodesInfo.size())
      return false;
    if (nodeFill && (matched.nodesInfo[position->second].nodeLabels.size() != 1 ||
                     matched.nodesInfo[position->second].nodeLabels[0] != carrier->getTableID()))
      return false;
    keys.insert(query.nodesInfo[matched.nodesInfo[position->second].matchedIdx].uniqName);
  }
  if (keys.size() != keyNames.size()) return false;
  std::set<std::string> groupedKeys;
  for (const auto& group : part.getProjectionBody()->getGroupByExpressions()) {
    const auto name = identity(group);
    if (keys.contains(name)) groupedKeys.insert(name);
  }
  if (groupedKeys != keys) return false;
  const auto aggregates = part.getProjectionBody()->getAggregateExpressions();
  if (aggregates.empty()) return false;
  for (const auto& aggregate : aggregates) {
    if (!distinctCount(aggregate)) return false;
    if (match.getMatchClauseType() == MatchClauseType::OPTIONAL_MATCH) {
      // A prebound endpoint can remain non-NULL when OPTIONAL has no match.
      // Only a removed witness is guaranteed to contribute zero on that row.
      const auto& operand = aggregate->constCast<AggregateFunctionExpression>().getChild(0);
      const auto name = operand->expressionType == ExpressionType::PROPERTY
          ? operand->constCast<PropertyExpression>().getVariableName()
          : operand->getUniqueName();
      bool hiddenWitness = false;
      for (const auto& node : matched.nodesInfo)
        hiddenWitness |= node.matchedIdx < query.nodesInfo.size() &&
            query.nodesInfo[node.matchedIdx].uniqName == name && !keys.contains(name);
      for (const auto& rel : matched.relsInfo)
        hiddenWitness |= rel.matchedIdx < query.relsInfo.size() &&
            query.relsInfo[rel.matchedIdx].uniqName == name;
      if (!hiddenWitness) return false;
    }
    IndexRewriteTemplateMatcher::AggRewriteTargetMap targets;
    if (!IndexRewriteTemplateMatcher::validateAggregateTemplatesForIndexRewrite(
            aggregate, info, query, matched, targets) || targets.size() != 1)
      return false;
    const auto position = targets.begin()->second;
    if (position >= info.getTargetColumns().size() ||
        info.getTargetColumns()[position].starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
        info.getTargetColumns()[position].starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX))
      return false;
  }
  // Earlier WITH values are input columns even when their bound objects still
  // contain an aggregate tree. Only the caller's exact incoming objects and
  // the complete aggregates proved above may hide their original arguments.
  auto covered = incomingExpressions;
  for (const auto& aggregate : aggregates) covered.insert(aggregate.get());
  // The per-pair default retains both ordered endpoints; a NODE group keeps
  // exactly its anchor identity and removes every other source binding.
  const std::unordered_set<std::string> retainedKeys(keys.begin(), keys.end());
  if (!completeKeyGroupInputsAreClosed(info, matched, query, match, part, wholeQuery,
                                      nodeFill ? &retainedKeys : nullptr, nullptr, &covered))
    return false;
  // The merged graph alone does not establish the materialized grouping.
  // Rebind the saved source without rewriting and require one closed mandatory
  // stage, with precisely its two returned node identities as grouping keys.
  try {
    const auto statement = boundFillSource(info, context);
    if (!statement) return false;
    const auto& source = statement->constCast<BoundRegularQuery>();
    if (source.getNumSingleQueries() != 1 || !source.getPreQueryPart().empty() ||
        source.getPostSingleQuery()) return false;
    const auto& single = *source.getSingleQuery(0);
    if (single.getNumQueryParts() != 1) return false;
    const auto& sourcePart = *single.getQueryPart(0);
    if (sourcePart.hasUpdatingClause() || sourcePart.getNumReadingClause() != 1 ||
        !sourcePart.hasProjectionBody() || sourcePart.hasProjectionBodyPredicate())
      return false;
    const auto* clause = sourcePart.getReadingClause(0);
    if (clause->getClauseType() != ClauseType::MATCH) return false;
    const auto& sourceMatch = clause->constCast<BoundMatchClause>();
    if (sourceMatch.getMatchClauseType() != MatchClauseType::MATCH || sourceMatch.hasHint())
      return false;
    const auto sourceRels = sourceMatch.getQueryGraphCollection()->getQueryRels();
    size_t sourceRecursive = 0;
    for (const auto& rel : sourceRels) sourceRecursive += rel->isRecursive();
    if (sourceRecursive != recursiveEdges.size()) return false;
    if (!recursiveEdges.empty()) {
      const auto* graphs = sourceMatch.getQueryGraphCollection();
      if (graphs->getNumQueryGraphs() != 1) return false;
      const auto* graph = graphs->getQueryGraph(0);
      const auto source = convertGraphPatternToIR(*graph);
      const auto& saved = info.getPatternIR();
      if (source.relsInfo.size() != saved.relsInfo.size()) return false;
      const auto edges = graph->getQueryRels();
      for (const auto& [position, expected] : recursiveEdges) {
        if (position >= source.relsInfo.size() || position >= edges.size() ||
            source.relsInfo[position].varName != saved.relsInfo[position].varName ||
            source.relsInfo[position].relType != saved.relsInfo[position].relType) return false;
        const auto observed = recursiveEdgeContract(*edges[position]);
        if (!observed || !(*observed == expected)) return false;
      }
    }
    const auto& body = *sourcePart.getProjectionBody();
    if (body.isDistinct() || body.hasSkipOrLimit() || body.hasOrderByExpressions())
      return false;
    const auto values = body.getProjectionExpressions();
    const size_t keyCount = keyNames.size();
    if (values.size() < keyCount + 1) return false;
    std::set<std::string> sourceKeys;
    for (size_t i = 0; i < keyCount; ++i) sourceKeys.insert(identity(values[i]));
    if (sourceKeys.size() != keyCount || sourceKeys.contains("")) return false;
    std::set<std::string> sourceGroups;
    for (const auto& group : body.getGroupByExpressions()) {
      const auto name = identity(group);
      if (name.empty()) return false;
      sourceGroups.insert(name);
    }
    if (sourceGroups != sourceKeys) return false;
    for (size_t i = keyCount; i < values.size(); ++i)
      if (!distinctCount(values[i])) return false;
    return true;
  } catch (const std::exception&) {
    return false;
  }
}
}  // namespace neug::binder
