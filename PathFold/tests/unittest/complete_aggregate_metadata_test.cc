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
// Exercise legacy computed-value discovery using compiler metadata only.
// These AVG/floating-SUM fixtures explicitly opt into legacy materialization;
// the production default continues to require canonical base aggregates.
// FILL statements are bound to register their definitions, never executed.
// No database instance or graph records are created by this suite.
#include <gtest/gtest.h>
#include <cstdlib>
#include <optional>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/bound_statement_result.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/expression/parsed_literal_expression.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/operator/logical_filter.h"
#include "neug/compiler/planner/operator/scan/logical_scan_node_table.h"
#include "neug/utils/exception/exception.h"

namespace neug::binder {
namespace {

bool containsOperator(const std::shared_ptr<planner::LogicalOperator>& op,
                      planner::LogicalOperatorType type) {
  if (!op) return false;
  if (op->getOperatorType() == type) return true;
  for (const auto& child : op->getChildren()) {
    if (containsOperator(child, type)) return true;
  }
  return false;
}

bool isNamedProperty(const std::shared_ptr<Expression>& expression,
                     const std::string& name) {
  return expression && expression->expressionType == common::ExpressionType::PROPERTY &&
      expression->constCast<PropertyExpression>().getPropertyName() == name;
}

bool scansProperty(const std::shared_ptr<planner::LogicalOperator>& op,
                   const std::string& name) {
  if (!op) return false;
  if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE) {
    const auto& scan = op->constCast<planner::LogicalScanNodeTable>();
    for (const auto& property : scan.getProperties()) {
      if (isNamedProperty(property, name)) return true;
    }
  }
  for (const auto& child : op->getChildren()) {
    if (scansProperty(child, name)) return true;
  }
  return false;
}

bool hasPresencePredicate(const std::shared_ptr<planner::LogicalOperator>& op) {
  if (!op) return false;
  std::shared_ptr<Expression> predicate;
  if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE) {
    predicate = op->constCast<planner::LogicalScanNodeTable>().getPredicates();
  } else if (op->getOperatorType() == planner::LogicalOperatorType::FILTER) {
    predicate = op->constCast<planner::LogicalFilter>().getPredicate();
  }
  if (isNamedProperty(predicate, "present") &&
      predicate->getDataType().getLogicalTypeID() == common::LogicalTypeID::BOOL) {
    return true;
  }
  for (const auto& child : op->getChildren()) {
    if (hasPresencePredicate(child)) return true;
  }
  return false;
}

class CompleteAggregateMetadata : public ::testing::Test {
 protected:
  void SetUp() override {
    if (const auto* value = std::getenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS"))
      previousLegacy = value;
    setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1", 1);
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: A
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: avg_value
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 2
          property_name: sum_value
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 3
          property_name: count_value
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 4
          property_name: present
          property_type:
            primitive_type: DT_BOOL
        - property_id: 5
          property_name: category
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: B
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: score
          property_type:
            primitive_type: DT_DOUBLE
      primary_keys: [id]
  edge_types:
    - type_name: R
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: A, destination_vertex: B, relation: MANY_TO_MANY}
      properties: []
    - type_name: S
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: A, destination_vertex: A, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }

  void TearDown() override {
    if (previousLegacy)
      setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", previousLegacy->c_str(), 1);
    else
      unsetenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS");
  }

  std::optional<std::string> previousLegacy;

  void registerSource(const std::string& columns, const std::string& source,
                      bool ready = true) {
    const auto statements = parser::Parser::parseQuery(
        "FILL A(" + columns + ") FROM (" + source + ")");
    ASSERT_EQ(statements.size(), 1u);
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*statements[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    // SUM may use the canonical route even with legacy opt-in enabled.
    // AVG requires the compatibility route. Both retain their exact source.
    ASSERT_FALSE(info.getSourceQuery().empty());
    // This isolated catalog models an already-built snapshot. Marking it READY
    // is a metadata transition, not execution of the materialization.
    if (ready) {
      context->getCatalog()->markExtendedIndexReady(entries[0]->getName());
    }
  }

  // The binder rejects sources whose groups or values incremental maintenance
  // cannot keep (DISTINCT/SKIP/LIMIT, non-key grouping, AVG over an expression):
  // nothing is registered, so no query can read them.
  void expectRejectedSource(const std::string& columns, const std::string& source) {
    const auto statements = parser::Parser::parseQuery(
        "FILL A(" + columns + ") FROM (" + source + ")");
    ASSERT_EQ(statements.size(), 1u);
    Binder binder(context.get());
    EXPECT_THROW(binder.bind(*statements[0]), exception::BinderException);
    EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction()).empty());
  }

  void registerAggregate(const std::string& aggregate = "AVG(b.score)",
                         const std::string& column = "avg_value",
                         const std::string& predicate = "") {
    registerSource(column + ", present",
                   "MATCH (a:A)-[:R]->(b:B) " +
                       (predicate.empty() ? "" : "WHERE " + predicate + " ") +
                       "RETURN a.id, " + aggregate + ", true");
  }

  std::unique_ptr<main::PreparedStatement> prepare(const std::string& query) {
    auto result = context->prepare(query);
    EXPECT_TRUE(result->isSuccess()) << result->getErrorMessage() << "\n" << query;
    if (result->isSuccess()) {
      EXPECT_NE(result->logicalPlan, nullptr);
    }
    return result;
  }

  void expectDirectRead(const std::string& query,
                        const std::string& column = "avg_value") {
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    ASSERT_NE(result->logicalPlan, nullptr);
    const auto text = result->logicalPlan->toString();
    const auto root = result->logicalPlan->getLastOperator();
    // Printable expressions may use output aliases such as "mean". The
    // property AST identifies the persisted column that the scan really reads.
    EXPECT_TRUE(scansProperty(root, column)) << text;
    // Predicate pushdown can absorb FILTER into SCAN_NODE_TABLE.
    EXPECT_TRUE(hasPresencePredicate(root)) << text;
    EXPECT_FALSE(containsOperator(root, planner::LogicalOperatorType::AGGREGATE))
        << text;
    EXPECT_FALSE(containsOperator(root, planner::LogicalOperatorType::EXTEND))
        << text;
    const auto types = result->getStatementResult()->getColumnTypes();
    ASSERT_FALSE(types.empty());
    EXPECT_EQ(types.back().getLogicalTypeID(), common::LogicalTypeID::DOUBLE);
  }

  void expectOriginalAggregate(const std::string& query,
                               const std::string& column = "avg_value") {
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    ASSERT_NE(result->logicalPlan, nullptr);
    const auto text = result->logicalPlan->toString();
    const auto root = result->logicalPlan->getLastOperator();
    EXPECT_FALSE(scansProperty(root, column)) << text;
    EXPECT_TRUE(containsOperator(root, planner::LogicalOperatorType::AGGREGATE))
        << text;
    EXPECT_TRUE(containsOperator(root, planner::LogicalOperatorType::EXTEND))
        << text;
  }

  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(CompleteAggregateMetadata, AverageUsesSavedValueAfterVariableRenaming) {
  registerAggregate();
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) RETURN x.id AS key, AVG(y.score) AS mean");
}

TEST_F(CompleteAggregateMetadata, GraphIdentityAndPrimaryKeyDefineSameGroup) {
  registerAggregate();
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) RETURN x AS node, AVG(y.score) AS mean");
}

TEST_F(CompleteAggregateMetadata, FloatingSumIsReadWithoutRegrouping) {
  registerAggregate("SUM(b.score)", "sum_value");
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) RETURN x.id, SUM(y.score)", "sum_value");
}

TEST_F(CompleteAggregateMetadata, TruePresenceDefaultCannotInventMissingSumGroups) {
  registerAggregate("SUM(b.score)", "sum_value");
  auto* table = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "A");
  auto& property = const_cast<PropertyDefinition&>(table->getProperty("present"));
  property.defaultExpr = std::make_unique<parser::ParsedLiteralExpression>(common::Value(true), "true");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, SUM(y.score)", "sum_value");
}

TEST_F(CompleteAggregateMetadata, DistinctAverageUsesExactlyMatchingStoredValue) {
  registerAggregate("AVG(DISTINCT b.score)");
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(DISTINCT y.score)");
}

TEST_F(CompleteAggregateMetadata, DistinctSumUsesExactlyMatchingStoredValue) {
  registerAggregate("SUM(DISTINCT b.score)", "sum_value");
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) RETURN x.id, SUM(DISTINCT y.score)",
                   "sum_value");
}

TEST_F(CompleteAggregateMetadata, MatchingSourcePredicateIsStructurallyRenamed) {
  registerAggregate("AVG(b.score)", "avg_value", "b.score > 0");
  expectDirectRead("MATCH (x:A)-[:R]->(y:B) WHERE y.score > 0 "
                   "RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, ConsecutiveMandatoryMatchesShareSourceNormalization) {
  registerSource("avg_value, present",
                 "MATCH (a:A)-[:R]->(b:B) WHERE b.score > 0 "
                 "MATCH (a)-[:R]->(c:B) WHERE c.score > 1 "
                 "RETURN a.id, AVG(b.score), true");
  expectDirectRead("MATCH (x:A)-[:R]->(y:B), (x)-[:R]->(z:B) "
                   "WHERE y.score > 0 AND z.score > 1 "
                   "RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, PresenceDoesNotReplaceNullableAverageWithZero) {
  // AVG over a nullable expression is not maintained incrementally, so the
  // stored value can never stand in for it (nor be replaced by zero).
  expectRejectedSource("avg_value, present",
                       "MATCH (a:A)-[:R]->(b:B) RETURN a.id, "
                       "AVG(CASE WHEN b.score > 0 THEN b.score ELSE NULL END), true");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, "
                          "AVG(CASE WHEN y.score > 0 THEN y.score ELSE NULL END) AS mean");
}

TEST_F(CompleteAggregateMetadata, OrderByKeepsAliasesAndDoubleOutput) {
  registerAggregate();
  const std::string query = "MATCH (x:A)-[:R]->(y:B) "
      "RETURN x.id AS node_key, AVG(y.score) AS result "
      "ORDER BY result DESC, node_key LIMIT 5";
  expectDirectRead(query);
  const auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(result->getStatementResult()->getColumnNames(),
            (std::vector<std::string>{"node_key", "result"}));
  const auto types = result->getStatementResult()->getColumnTypes();
  ASSERT_EQ(types.size(), 2u);
  EXPECT_EQ(types[0].getLogicalTypeID(), common::LogicalTypeID::INT64);
  EXPECT_EQ(types[1].getLogicalTypeID(), common::LogicalTypeID::DOUBLE);
  EXPECT_TRUE(containsOperator(result->logicalPlan->getLastOperator(),
                               planner::LogicalOperatorType::ORDER_BY));
}

TEST_F(CompleteAggregateMetadata, UnionBranchesKeepOutputContractAndMultiplicity) {
  registerAggregate();
  for (const auto* operation : {"UNION", "UNION ALL"}) {
    SCOPED_TRACE(operation);
    const std::string query =
        "MATCH (x:A)-[:R]->(y:B) "
        "RETURN x.id AS node_key, AVG(y.score) AS result " +
        std::string(operation) +
        " MATCH (u:A)-[:R]->(v:B) "
        "RETURN u.id AS node_key, AVG(v.score) AS result";
    expectDirectRead(query);
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    EXPECT_EQ(result->getStatementResult()->getColumnNames(),
              (std::vector<std::string>{"node_key", "result"}));
    const auto types = result->getStatementResult()->getColumnTypes();
    ASSERT_EQ(types.size(), 2u);
    EXPECT_EQ(types[0].getLogicalTypeID(), common::LogicalTypeID::INT64);
    EXPECT_EQ(types[1].getLogicalTypeID(), common::LogicalTypeID::DOUBLE);
    const auto root = result->logicalPlan->getLastOperator();
    EXPECT_TRUE(containsOperator(root, planner::LogicalOperatorType::UNION_ALL));
    EXPECT_EQ(containsOperator(root, planner::LogicalOperatorType::DISTINCT),
              std::string(operation) == "UNION")
        << result->logicalPlan->toString();
  }
}

TEST_F(CompleteAggregateMetadata, GlobalAverageCannotRollUpStoredAverages) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, UndirectedMatchCannotReadDirectedSameLabelGroup) {
  registerSource("avg_value, present",
                 "MATCH (a:A)-[:S]->(b:A) RETURN a.id, AVG(b.category), true");
  expectOriginalAggregate("MATCH (x:A)-[:S]-(y:A) RETURN x.id, AVG(y.category)");
}

TEST_F(CompleteAggregateMetadata, CallUnionWithOuterInputCannotAssumeSingletonInput) {
  registerAggregate();
  const std::string query =
      "MATCH (x:A)-[:R]->(seed:B) WITH x CALL (x) { "
      "MATCH (x)-[:R]->(y:B) RETURN x.id AS node_key, AVG(y.score) AS result "
      "UNION ALL "
      "MATCH (x)-[:R]->(z:B) RETURN x.id AS node_key, AVG(z.score) AS result "
      "} RETURN node_key, result";
  const auto statements = parser::Parser::parseQuery(query);
  ASSERT_EQ(statements.size(), 1u);
  Binder binder(context.get());
  const auto bound = binder.bindForIndexEnumeration(*statements[0]);
  ASSERT_FALSE(bound->getPreQueryPart().empty());
  ASSERT_EQ(bound->getNumSingleQueries(), 2u);
  expectOriginalAggregate(query);
}

TEST_F(CompleteAggregateMetadata, AdditionalGroupingKeyCannotReadCoarserGroup) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, y.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, NonUniquePropertyCannotReplaceIdentityGrouping) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.category, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, ChangedSourceFilterDoesNotUseSavedAverage) {
  registerAggregate("AVG(b.score)", "avg_value", "b.score > 0");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) WHERE y.score > 1 "
                          "RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, MissingSourceFilterDoesNotUseSavedAverage) {
  registerAggregate("AVG(b.score)", "avg_value", "b.score > 0");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, NewHiddenFilterCannotBeAppliedToSavedAverage) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) WHERE y.score > 0 "
                          "RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, ExtraJoinCannotFallBackToSumOfAverages) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B), (x)-[:R]->(z:B) "
                          "RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, DistinctQueryCannotReadNonDistinctAverage) {
  registerAggregate();
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(DISTINCT y.score)");
}

TEST_F(CompleteAggregateMetadata, NonDistinctQueryCannotReadDistinctAverage) {
  registerAggregate("AVG(DISTINCT b.score)");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, DistinctSumCannotBeRolledUpAsOrdinarySum) {
  registerAggregate("SUM(DISTINCT b.score)", "sum_value");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN SUM(DISTINCT y.score)",
                          "sum_value");
}

TEST_F(CompleteAggregateMetadata, SourceLimitDoesNotRepresentEveryGroup) {
  expectRejectedSource("avg_value, present",
                       "MATCH (a:A)-[:R]->(b:B) RETURN a.id, AVG(b.score), true LIMIT 1");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, SourceExtraGroupingKeyIsNotOneRowPerAnchor) {
  expectRejectedSource("avg_value, count_value, present",
                       "MATCH (a:A)-[:R]->(b:B) RETURN a.id, AVG(b.score), b.id, true");
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, MissingPresenceCannotFallBackToSumOfAverages) {
  const auto statements = parser::Parser::parseQuery(
      "FILL A(avg_value) FROM (MATCH (a:A)-[:R]->(b:B) RETURN a.id, AVG(b.score))");
  Binder binder(context.get());
  // Without a user presence column the index keeps its own source row count,
  // so the definition is accepted; it is not ready, and the query keeps its
  // aggregate instead of summing stored averages.
  EXPECT_NO_THROW(binder.bind(*statements[0]));
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, FalseLiteralCannotProveGroupPresence) {
  const auto statements = parser::Parser::parseQuery(
      "FILL A(avg_value, present) FROM ("
      "MATCH (a:A)-[:R]->(b:B) RETURN a.id, AVG(b.score), false)");
  ASSERT_EQ(statements.size(), 1u);
  Binder binder(context.get());
  try {
    binder.bind(*statements[0]);
    FAIL() << "A false presence literal must be rejected during registration";
  } catch (const exception::BinderException& error) {
    EXPECT_NE(std::string(error.what()).find("presence requires a true literal"), std::string::npos);
  }
  EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction()).empty());
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

TEST_F(CompleteAggregateMetadata, BuildingSnapshotCannotBeReadAutomatically) {
  registerSource("avg_value, present",
                 "MATCH (a:A)-[:R]->(b:B) RETURN a.id, AVG(b.score), true", false);
  expectOriginalAggregate("MATCH (x:A)-[:R]->(y:B) RETURN x.id, AVG(y.score)");
}

}  // namespace
}  // namespace neug::binder
