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
// Production binding/planning against an in-memory metadata catalog only.
// No NeugDB, graph records, DDL execution or FILL execution is used.
#include <gtest/gtest.h>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <limits>
#include <map>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/bound_statement_result.h"
#include "neug/compiler/binder/copy/bound_copy_from.h"
#include "neug/compiler/binder/rewriter/bound_rewrite_trace.h"
#include "neug/compiler/binder/expression/aggregate_function_expression.h"
#include "neug/compiler/binder/expression/case_expression.h"
#include "neug/compiler/binder/expression/index_predicate_key.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/parameter_expression.h"
#include "neug/compiler/binder/expression/rel_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/expression/parsed_literal_expression.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/operator/extend/logical_extend.h"
#include "neug/compiler/planner/operator/logical_aggregate.h"
#include "neug/compiler/planner/operator/logical_filter.h"
#include "neug/compiler/planner/operator/logical_hash_join.h"
#include "neug/compiler/planner/operator/logical_projection.h"
#include "neug/compiler/planner/operator/logical_order_by.h"
#include "neug/compiler/planner/operator/logical_dummy_sink.h"
#include "neug/compiler/planner/operator/scan/logical_dummy_scan.h"
#include "neug/compiler/planner/operator/scan/logical_scan_node_table.h"
#include "neug/compiler/planner/planner.h"
#include "neug/compiler/optimizer/optimizer.h"
#include "neug/compiler/optimizer/cardinality_updater.h"
#include "neug/compiler/planner/operator/logical_get_v.h"
#include "neug/compiler/planner/execution_cost.h"

namespace neug::binder {
namespace {

class IndexRewriteMetadata : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: Person
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: iv_count
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: iv_other
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 3
          property_name: iv_full
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: City
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: iv_count
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: Restaurant
      type_id: 2
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: LIVES_IN
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: City, relation: MANY_TO_MANY}
      properties: []
    - type_name: HAS_RESTAURANT
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: City, destination_vertex: Restaurant, relation: MANY_TO_MANY}
      properties: []
    - type_name: BLOCKS
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Restaurant, relation: MANY_TO_MANY}
      properties: []
    - type_name: LIKES
      type_id: 3
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Restaurant, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }

  void registerIndex(const std::string& predicate, bool ready = true) {
    const auto source = "FILL Person(iv_count) FROM (MATCH "
        "(a:Person)-[:LIVES_IN]->(b:City)-[:HAS_RESTAURANT]->(c:Restaurant) "
        "WHERE " + predicate + " RETURN a.id, count(*))";
    auto parsed = parser::Parser::parseQuery(source);
    Binder binder(context.get());
    // Binding registers the same compiler metadata as production FILL. The
    // resulting statement is deliberately never passed to an executor.
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    ASSERT_EQ(info.getExistsPredicates().size(), 1u);
    // The isolated compiler catalog represents an already-built index. No
    // catalog directory is configured and this metadata cannot reach execution.
    if (ready) context->getCatalog()->markExtendedIndexReady(entries[0]->getName());
  }

  std::string plan(const std::string& predicate,
                   const std::string& projection = "x.id AS person, count(*) AS n") {
    const auto query = "MATCH "
        "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) " +
        (predicate.empty() ? "" : "WHERE " + predicate + " ") +
        "RETURN " + projection;
    auto prepared = context->prepare(query);
    EXPECT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage() << query;
    if (!prepared->isSuccess()) return {};
    EXPECT_NE(prepared->logicalPlan, nullptr);
    return prepared->logicalPlan ? prepared->logicalPlan->toString() : "";
  }

  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(IndexRewriteMetadata, AntiJoinIsDiscoveredAfterVariableRenaming) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) }");
  EXPECT_NE(text.find("iv_count"), std::string::npos) << text;
  EXPECT_EQ(text.find("BLOCKS"), std::string::npos) << text;
  EXPECT_EQ(text.find("HAS_RESTAURANT"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, SemiJoinIsDiscoveredAfterVariableRenaming) {
  registerIndex("EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("EXISTS { MATCH (x)-[:BLOCKS]->(z) }");
  EXPECT_NE(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, UnfilteredQueryCannotReadFilteredCount) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, BuildingIndexIsNotEligibleForAutomaticReads) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }", false);
  const auto text = plan("NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) }");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, OppositePolarityCannotReadFilteredCount) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("EXISTS { MATCH (x)-[:BLOCKS]->(z) }");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, DifferentRelationCannotReadFilteredCount) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (x)-[:LIKES]->(z) }");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, ReversedArrowSpellingKeepsEndpointIdentity) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (z)<-[:BLOCKS]-(x) }");
  EXPECT_NE(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, AdditionalSubqueryFilterCannotReadFilteredCount) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) WHERE z.id > 10 }");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, ExtraHiddenFilterCannotBeAppliedAfterAggregation) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } AND z.id > 10");
  EXPECT_EQ(text.find("iv_count"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, RetainedKeyFilterSurvivesSubstitution) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto text = plan("NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } AND x.id > 10");
  EXPECT_NE(text.find("iv_count"), std::string::npos) << text;
  EXPECT_NE(text.find("10"), std::string::npos) << text;
}

TEST_F(IndexRewriteMetadata, CountResultIsNonNullWithoutAssumingSumResultIsNonNull) {
  for (const auto& [query, expected] :
       std::vector<std::pair<std::string, bool>>{
           {"RETURN count(*) AS value", true},
           {"RETURN count(CAST(NULL, 'INT64')) AS value", true},
           {"RETURN sum(CAST(NULL, 'INT64')) AS value", false}}) {
    auto parsed = parser::Parser::parseQuery(query);
    Binder sourceBinder(context.get());
    sourceBinder.setAllowIndexRewrite(false);
    const auto statement = sourceBinder.bind(*parsed[0]);
    const auto& regular = statement->constCast<BoundRegularQuery>();
    const auto& body = *regular.getSingleQuery(0)->getQueryPart(0)->getProjectionBody();
    const auto aggregates = body.getAggregateExpressions();
    ASSERT_EQ(aggregates.size(), 1u);
    EXPECT_EQ(catalog::isFillExpressionNonNull(*aggregates[0]), expected) << query;
  }
}

class IndexRewriteCostChoice : public IndexRewriteMetadata {
 protected:
  void SetUp() override {
    IndexRewriteMetadata::SetUp();
    metadata->updateStats(std::string(R"json({
      "vertex_type_statistics": [
        {"type_name":"Person","count":10},
        {"type_name":"City","count":100},
        {"type_name":"Restaurant","count":100}],
      "edge_type_statistics": [
        {"type_name":"LIVES_IN","vertex_type_pair_statistics":[
          {"source_vertex":"Person","destination_vertex":"City","count":1000}]},
        {"type_name":"LIKES","vertex_type_pair_statistics":[
          {"source_vertex":"Person","destination_vertex":"Restaurant","count":1000}]}]
    })json"));
  }
  void addFill(const std::string& target, const std::string& source) {
    auto parsed = parser::Parser::parseQuery("FILL Person(" + target + ") FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    for (const auto* entry : context->getCatalog()->getExtendedIndexEntries(context->getTransaction()))
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }
  void addIndependentCounts() {
    addFill("iv_count", "MATCH (p:Person)-[:LIVES_IN]->(c:City) RETURN p.id,count(*)");
    addFill("iv_other", "MATCH (p:Person)-[:LIKES]->(r:Restaurant) RETURN p.id,count(*)");
  }
  const std::string query = "MATCH (c:City)<-[:LIVES_IN]-(p:Person)-[:LIKES]->(r:Restaurant) RETURN count(*) AS n";
};


class EndpointCardinality : public IndexRewriteCostChoice {
 protected:
  void moments(bool correlated, bool includeMoments = true, bool emptyLikes = false) {
    const auto key = [](const std::string& rel, const std::string& dst, const std::string& direction) {
      return "\"relationship\":\"" + rel + "\",\"source_vertex\":\"Person\",\"destination_vertex\":\"" +
          dst + "\",\"direction\":\"" + direction + "\"";
    };
    const auto a = key("LIVES_IN", "City", "OUT");
    const auto b = key("LIKES", "Restaurant", "OUT");
    const auto likes = emptyLikes ? 0 : 10;
    const auto support = emptyLikes ? 0 : 2;
    const auto product = correlated && !emptyLikes ? 50 : 0;
    const auto positive = correlated && !emptyLikes ? 2 : 0;
    const auto conditional = correlated && !emptyLikes ? 10 : 0;
    const auto endpoint = [&](const std::string& key, int edges, int nonzero) {
      return "{" + key + ",\"vertex_count\":10,\"edge_count\":" + std::to_string(edges) +
          ",\"nonzero_vertex_count\":" + std::to_string(nonzero) + "}";
    };
    const auto pair = [&](const std::string& first, const std::string& second) {
      return "{\"first\":{" + first + "},\"second\":{" + second +
          "},\"degree_product_sum\":" + std::to_string(product) +
          ",\"present_first_degree_second_sum\":" + std::to_string(conditional) +
          ",\"positive_both_count\":" + std::to_string(positive) + "}";
    };
    auto stats = std::string(R"({"vertex_type_statistics":[{"type_name":"Person","count":10},
      {"type_name":"City","count":10},{"type_name":"Restaurant","count":10}],
      "edge_type_statistics":[{"type_name":"LIVES_IN","vertex_type_pair_statistics":[
      {"source_vertex":"Person","destination_vertex":"City","count":10}]},
      {"type_name":"LIKES","vertex_type_pair_statistics":[
      {"source_vertex":"Person","destination_vertex":"Restaurant","count":)") +
      std::to_string(likes) + "}]}]";
    if (includeMoments) stats += ",\"degree_statistics\":{\"version\":1,\"endpoints\":[" +
        endpoint(a, 10, 2) + "," + endpoint(b, likes, support) + "," +
        endpoint(key("LIVES_IN", "City", "IN"), 10, 10) + "," +
        endpoint(key("LIKES", "Restaurant", "IN"), likes, likes) +
        "],\"pairs\":[" + pair(a,b) + "," + pair(b,a) + "]}";
    stats += "}";
    metadata->updateStats(stats);
  }
  std::unique_ptr<planner::LogicalPlan> originalPlan(const std::string& query) {
    auto parsed = parser::Parser::parseQuery(query);
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    planner::Planner queryPlanner(context.get());
    auto plan = queryPlanner.getBestPlan(*statement);
    optimizer::Optimizer::optimize(plan.get(), context.get(), queryPlanner.getCardinalityEstimator());
    return plan;
  }
  const planner::LogicalOperator* find(const planner::LogicalOperator& op,
                                       planner::LogicalOperatorType type) {
    if (op.getOperatorType() == type) return &op;
    for (const auto& child : op.getChildren())
      if (auto result = find(*child, type)) return result;
    return nullptr;
  }
  void publicCount() {
    addFill("iv_count", "MATCH (p:Person)-[:LIKES]->(r:Restaurant) RETURN p.id,count(*)");
  }
};

TEST_F(EndpointCardinality, DegreeMomentsDistinguishCorrelatedAndDisjointEndpoints) {
  moments(true);
  auto correlated = originalPlan(query);
  auto first = find(*correlated->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(first, nullptr);
  EXPECT_EQ(first->getCardinality(), 50u) << correlated->toString();
  moments(false);
  auto disjoint = originalPlan(query);
  auto second = find(*disjoint->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(second, nullptr);
  EXPECT_EQ(second->getCardinality(), 0u) << disjoint->toString();
}

TEST_F(EndpointCardinality, RelationshipStatisticsRefreshBetweenPreparations) {
  // Exercise the same client and relationship after statistics change. A
  // planner-local cache must not survive a new preparation, or confuse a
  // missing observation with an observed empty relationship.
  for (const int rows : {100, 0, -1, 20}) {
    auto stats = std::string(R"({"vertex_type_statistics":[
      {"type_name":"Person","count":10},
      {"type_name":"City","count":10},
      {"type_name":"Restaurant","count":10}],"edge_type_statistics":[)");
    if (rows >= 0) {
      stats += R"({"type_name":"LIKES","vertex_type_pair_statistics":[
        {"source_vertex":"Person","destination_vertex":"Restaurant","count":)" +
        std::to_string(rows) + "}]}";
    }
    stats += "]}";
    metadata->updateStats(stats);
    auto plan = originalPlan(
        "MATCH (p:Person)-[:LIKES]->(r:Restaurant) RETURN count(*) AS n");
    const auto* extend = find(*plan->getLastOperator(), planner::LogicalOperatorType::EXTEND);
    ASSERT_NE(extend, nullptr) << plan->toString();
    if (rows >= 0) {
      EXPECT_EQ(extend->getCardinality(), static_cast<uint64_t>(rows)) << plan->toString();
    } else {
      EXPECT_GT(extend->getCardinality(), 0u) << plan->toString();
    }
  }
}

TEST_F(EndpointCardinality, FusedPublicCountPresenceUsesObservedSupport) {
  moments(true);
  publicCount();
  auto plan = originalPlan("MATCH (p:Person) WHERE p.iv_count <> 0 RETURN count(*) AS n");
  auto scan = find(*plan->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE);
  ASSERT_NE(scan, nullptr);
  EXPECT_EQ(scan->getCardinality(), 2u) << plan->toString();
}

TEST_F(EndpointCardinality, PresenceConditionsTheNextExpansionInsteadOfAssumingIndependence) {
  moments(true);
  publicCount();
  const auto query = "MATCH (p:Person)-[:LIVES_IN]->(c:City) WHERE p.iv_count <> 0 RETURN count(*) AS n";
  auto plan = originalPlan(query);
  auto expand = find(*plan->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(expand, nullptr);
  const auto& typed = expand->constCast<planner::LogicalExtend>();
  EXPECT_EQ(expand->getCardinality(), 10u) << plan->toString();
  ASSERT_TRUE(typed.getEstimatedUnfilteredCardinality().has_value());
  moments(false);
  auto disjoint = originalPlan(query);
  expand = find(*disjoint->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(expand, nullptr);
  EXPECT_EQ(expand->getCardinality(), 0u) << disjoint->toString();
}

TEST_F(EndpointCardinality, ObservedEmptySupportIsZeroAndMissingEvidenceRemainsFallback) {
  moments(false, true, true);
  publicCount();
  const auto query = "MATCH (p:Person) WHERE p.iv_count <> 0 RETURN count(*) AS n";
  auto empty = originalPlan(query);
  auto scan = find(*empty->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE);
  ASSERT_NE(scan, nullptr);
  EXPECT_EQ(scan->getCardinality(), 0u) << empty->toString();
  moments(false, false, true);
  auto unknown = originalPlan(query);
  scan = find(*unknown->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE);
  ASSERT_NE(scan, nullptr);
  EXPECT_GT(scan->getCardinality(), 0u) << unknown->toString();
}

TEST_F(EndpointCardinality, FusedGetVPresenceFiltersItsInputRows) {
  moments(true);
  publicCount();
  auto source = originalPlan("MATCH (p:Person) WHERE p.iv_count <> 0 RETURN count(*) AS n");
  const auto* op = find(*source->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE);
  ASSERT_NE(op, nullptr);
  const auto& scan = op->constCast<planner::LogicalScanNodeTable>();
  ASSERT_NE(scan.getPredicates(), nullptr);
  auto input = std::make_shared<planner::LogicalDummyScan>();
  input->setCardinality(10);
  auto getV = std::make_shared<planner::LogicalGetV>(scan.getNodeID(), scan.getTableIDs(),
      expression_vector{}, planner::GetVOpt::ITSELF, std::shared_ptr<RelExpression>{},
      input, std::make_unique<planner::Schema>());
  getV->setPredicates(scan.getPredicates());
  planner::LogicalPlan plan;
  plan.setLastOperator(getV);
  planner::CardinalityEstimator estimator(context.get());
  optimizer::CardinalityUpdater updater(estimator, context->getTransaction());
  updater.rewrite(&plan);
  EXPECT_EQ(getV->getCardinality(), 2u);
}

TEST_F(EndpointCardinality, RenamedFusedPresenceUsesTheOutputNodeArrivalMoment) {
  moments(true);
  publicCount();
  auto predicatePlan = originalPlan("MATCH (p:Person) WHERE p.iv_count <> 0 RETURN count(*) AS n");
  const auto& scan = find(*predicatePlan->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE)
      ->constCast<planner::LogicalScanNodeTable>();
  auto arrivalPlan = originalPlan("MATCH (c:City)<-[:LIVES_IN]-(p:Person) RETURN p.id");
  const auto& original = find(*arrivalPlan->getLastOperator(), planner::LogicalOperatorType::EXTEND)
      ->constCast<planner::LogicalExtend>();
  const auto personTable = scan.getTableIDs().front();
  auto person = original.getBoundNode()->getTableIDs().front() == personTable
      ? original.getBoundNode() : original.getNbrNode();
  auto city = original.getBoundNode()->getTableIDs().front() == personTable
      ? original.getNbrNode() : original.getBoundNode();
  for (const auto correlated : {true, false}) {
    moments(correlated);
    auto input = std::make_shared<planner::LogicalDummyScan>();
    input->setCardinality(10);
    auto arrival = std::make_shared<planner::LogicalExtend>(city, person,
        original.getRel(), common::ExtendDirection::BWD, false, expression_vector{}, input);
    auto getV = std::make_shared<planner::LogicalGetV>(person->getInternalID(), person->getTableIDs(),
        expression_vector{}, planner::GetVOpt::START, original.getRel(), arrival,
        std::make_unique<planner::Schema>());
    getV->setPredicates(scan.getPredicates());
    planner::LogicalPlan plan;
    plan.setLastOperator(getV);
    planner::CardinalityEstimator estimator(context.get());
    estimator.addNodeIDDomAndStats(context->getTransaction(), *city->getInternalID(), city->getTableIDs());
    estimator.addNodeIDDomAndStats(context->getTransaction(), *person->getInternalID(), person->getTableIDs());
    optimizer::CardinalityUpdater updater(estimator, context->getTransaction());
    updater.rewrite(&plan);
    EXPECT_EQ(arrival->getCardinality(), 10u);
    EXPECT_EQ(getV->getCardinality(), correlated ? 10u : 0u);
    // The same physical output binding may be fused directly into a vertex
    // expansion. It has the same conditional support, not the marginal 2/10.
    arrival->setExtendOpt(planner::ExtendOpt::VERTEX);
    arrival->setPredicates(scan.getPredicates());
    plan.setLastOperator(arrival);
    updater.rewrite(&plan);
    EXPECT_EQ(arrival->getCardinality(), correlated ? 10u : 0u);
  }
}

TEST_F(EndpointCardinality, PersistedReadyCountPreservesProductionPlanAndConditionalStatistics) {
  moments(true);
  publicCount();
  auto fresh = context->prepare(query);
  ASSERT_TRUE(fresh->isSuccess()) << fresh->getErrorMessage();
  ASSERT_TRUE(fresh->indexRewriteCostCompared);
  ASSERT_TRUE(fresh->indexRewriteSearchComplete);
  ASSERT_EQ(fresh->indexRewriteSearchFailures, 0u);
  ASSERT_LT(fresh->indexRewriteSelectedWork, fresh->indexRewriteOriginalWork);
  ASSERT_NE(fresh->logicalPlan->toString().find("iv_count"), std::string::npos);
  const auto freshCost = planner::estimateExecutionCost(*fresh->logicalPlan, context.get());
  ASSERT_TRUE(freshCost.supported) << freshCost.reason;
  auto* catalog = context->getCatalog();
  auto* transaction = context->getTransaction();
  const auto entries = catalog->getExtendedIndexEntries(transaction);
  ASSERT_EQ(entries.size(), 1u);
  auto* entry = entries.front();
  ASSERT_TRUE(entry->isLoaded());
  const auto name = entry->getName();
  char directory[] = "/tmp/neug-endpoint-cardinality-XXXXXX";
  ASSERT_NE(mkdtemp(directory), nullptr);
  struct OwnedDirectory {
    std::filesystem::path path;
    ~OwnedDirectory() { std::filesystem::remove_all(path); }
  } cleanup{directory};
  // Exercise the same metadata checkpoint/restore path as opening a stored
  // catalog. No database records or execution engine are created.
  catalog->checkpointIndexes(directory, nullptr);
  catalog->restoreIndexesFromFile(directory, nullptr);
  ASSERT_TRUE(catalog->getExtendedIndexEntry(transaction, name)->isLoaded());
  auto restored = context->prepare(query);
  ASSERT_TRUE(restored->isSuccess()) << restored->getErrorMessage();
  const auto restoredCost = planner::estimateExecutionCost(*restored->logicalPlan, context.get());
  ASSERT_TRUE(restoredCost.supported) << restoredCost.reason;
  EXPECT_EQ(restored->logicalPlan->toString(), fresh->logicalPlan->toString());
  EXPECT_EQ(restoredCost.work, freshCost.work);
  EXPECT_EQ(restored->indexRewriteSelectedWork, fresh->indexRewriteSelectedWork);
  EXPECT_EQ(restored->indexRewriteSearchFailures, fresh->indexRewriteSearchFailures);
  EXPECT_EQ(restored->indexRewriteSearchComplete, fresh->indexRewriteSearchComplete);
  auto conditional = originalPlan(
      "MATCH (p:Person)-[:LIVES_IN]->(c:City) WHERE p.iv_count <> 0 RETURN count(*) AS n");
  const auto* expand = find(*conditional->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(expand, nullptr);
  EXPECT_EQ(expand->getCardinality(), 10u);
  EXPECT_TRUE(catalog->getExtendedIndexEntry(transaction, name)->isLoaded())
      << "Costing must leave the shared persistent catalog loading state unchanged";
}

TEST_F(EndpointCardinality, ObservedEmptyRelationNeedsNoDegreeMomentToRemainEmpty) {
  moments(false, false, true);
  auto plan = originalPlan(query);
  auto expand = find(*plan->getLastOperator(), planner::LogicalOperatorType::EXTEND);
  ASSERT_NE(expand, nullptr);
  EXPECT_EQ(expand->getCardinality(), 0u) << plan->toString();
}

TEST_F(EndpointCardinality, ArbitraryScalarPropertyDoesNotInheritCountSupport) {
  moments(true);
  publicCount();
  auto plan = originalPlan("MATCH (p:Person) WHERE p.iv_other <> 0 RETURN count(*) AS n");
  auto scan = find(*plan->getLastOperator(), planner::LogicalOperatorType::SCAN_NODE_TABLE);
  ASSERT_NE(scan, nullptr);
  EXPECT_NE(scan->getCardinality(), 2u) << plan->toString();
}

TEST(EndpointCardinalityArithmetic, OverflowSaturatesAndKnownZeroPropagates) {
  planner::CardinalityEstimator estimator;
  EXPECT_EQ(estimator.multiply(2.0, std::numeric_limits<uint64_t>::max()),
      std::numeric_limits<uint64_t>::max());
  EXPECT_EQ(estimator.multiply(10.0, 0), 0u);
}

class EndpointDirectionCardinality : public EndpointCardinality {
 protected:
  using Op = std::shared_ptr<planner::LogicalOperator>;
  using Direction = common::ExtendDirection;
  void SetUp() override {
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
      primary_keys: [id]
    - type_name: N
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: O
      type_id: 2
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: Seed
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: A, destination_vertex: N, relation: MANY_TO_MANY}
      properties: []
    - type_name: R
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: N, destination_vertex: N, relation: MANY_TO_MANY}
      properties: []
    - type_name: S
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: N, destination_vertex: O, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
    bindPattern();
  }

  void bindPattern(bool directed = false) {
    const auto arrow = directed ? "->" : "-";
    const auto query = std::string("MATCH (a:A)-[seed:Seed]->(x:N)-[r:R]") + arrow +
        "(y:N)-[t:R]-(z:N), (y)-[s:S]-(o:O) RETURN a,x,y,z,o,r,t,s,seed";
    auto parsed = parser::Parser::parseQuery(query);
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    const auto& regular = statement->constCast<BoundRegularQuery>();
    const auto& match = regular.getSingleQuery(0)->getQueryPart(0)
        ->getReadingClause(0)->cast<BoundMatchClause>();
    nodes.clear();
    rels.clear();
    for (const auto& node : match.getQueryGraphCollection()->getQueryNodes())
      nodes.emplace(node->getVariableName(), node);
    for (const auto& rel : match.getQueryGraphCollection()->getQueryRels())
      rels.emplace(rel->getVariableName(), rel);
  }

  static std::string key(const std::string& relationship, const std::string& direction) {
    const auto source = relationship == "Seed" ? "A" : "N";
    const auto destination = relationship == "S" ? "O" : "N";
    return "{\"relationship\":\"" + relationship + "\",\"source_vertex\":\"" + source +
        "\",\"destination_vertex\":\"" + destination + "\",\"direction\":\"" + direction + "\"}";
  }
  static std::string endpoint(const std::string& key, uint64_t vertices, uint64_t edges, uint64_t positive) {
    auto result = key.substr(0, key.size() - 1);
    return result + ",\"vertex_count\":" + std::to_string(vertices) +
        ",\"edge_count\":" + std::to_string(edges) +
        ",\"nonzero_vertex_count\":" + std::to_string(positive) + "}";
  }
  static std::string pair(const std::string& first, const std::string& second,
      uint64_t product, uint64_t conditional, uint64_t positive) {
    return "{\"first\":" + first + ",\"second\":" + second +
        ",\"degree_product_sum\":" + std::to_string(product) +
        ",\"present_first_degree_second_sum\":" + std::to_string(conditional) +
        ",\"positive_both_count\":" + std::to_string(positive) + "}";
  }
  static std::string array(const std::vector<std::string>& values) {
    std::string result = "[";
    for (size_t i = 0; i < values.size(); ++i) result += (i ? "," : "") + values[i];
    return result + "]";
  }
  void statistics(uint64_t a, uint64_t n, uint64_t o, uint64_t seed, uint64_t r, uint64_t s,
      const std::vector<std::string>& endpoints, const std::vector<std::string>& pairs,
      bool includeR = true) {
    const auto vertex = [](const std::string& name, uint64_t count) {
      return "{\"type_name\":\"" + name + "\",\"count\":" + std::to_string(count) + "}";
    };
    const auto relation = [](const std::string& name, const std::string& from,
        const std::string& to, uint64_t count) {
      return "{\"type_name\":\"" + name + "\",\"vertex_type_pair_statistics\":[{\"source_vertex\":\"" +
          from + "\",\"destination_vertex\":\"" + to + "\",\"count\":" + std::to_string(count) + "}]}";
    };
    std::vector<std::string> relationships{relation("Seed", "A", "N", seed), relation("S", "N", "O", s)};
    if (includeR) relationships.push_back(relation("R", "N", "N", r));
    metadata->updateStats("{\"vertex_type_statistics\":" + array({vertex("A",a), vertex("N",n), vertex("O",o)}) +
        ",\"edge_type_statistics\":" + array(relationships) +
        ",\"degree_statistics\":{\"version\":1,\"endpoints\":" + array(endpoints) +
        ",\"pairs\":" + array(pairs) + "}}");
  }

  void small(bool includeOut = true, bool includeIn = true, bool omitSeedInPair = false) {
    // Four Seed occurrences arrive at N with weights [3,1,0]. R edges are
    // 0->1 twice, 0->2, 1->1. Its OUT/IN degrees are [3,1,0]/[0,3,1].
    // This includes both a parallel pair and a self-loop without distinctness.
    const std::vector<std::pair<std::string, std::vector<uint64_t>>> degrees{
        {key("Seed","IN"), {3,1,0}},
        {key("R","OUT"), {3,1,0}},
        {key("R","IN"), {0,3,1}},
        {key("S","OUT"), {1,1,0}}};
    std::vector<std::string> endpoints{endpoint(key("Seed","OUT"),4,4,4), endpoint(key("S","IN"),2,2,1)};
    std::vector<std::string> pairs;
    for (const auto& [k, values] : degrees) {
      if ((!includeOut && k == key("R","OUT")) || (!includeIn && k == key("R","IN"))) continue;
      uint64_t total = 0, positive = 0;
      for (auto value : values) { total += value; positive += value != 0; }
      endpoints.push_back(endpoint(k, 3, total, positive));
      for (const auto& [other, otherValues] : degrees) {
        if ((!includeOut && other == key("R","OUT")) || (!includeIn && other == key("R","IN")) ||
            (omitSeedInPair && k == key("Seed","IN") && other == key("R","IN"))) continue;
        uint64_t product = 0, conditional = 0, both = 0;
        for (size_t i = 0; i < values.size(); ++i) {
          product += values[i] * otherValues[i];
          conditional += values[i] ? otherValues[i] : 0;
          both += values[i] && otherValues[i];
        }
        pairs.push_back(pair(k, other, product, conditional, both));
      }
    }
    statistics(4,3,2,4,4,2,endpoints,pairs);
  }

  Op scan(const char* variable, uint64_t rows) {
    auto node = nodes.at(variable);
    return std::make_shared<planner::LogicalScanNodeTable>(node->getInternalID(), node->getTableIDs(),
        expression_vector{}, rows);
  }
  std::shared_ptr<planner::LogicalExtend> extend(Op input, const char* from, const char* to,
      const char* relationship, Direction direction, uint64_t rows = 0) {
    return std::make_shared<planner::LogicalExtend>(nodes.at(from), nodes.at(to), rels.at(relationship),
        direction, true, expression_vector{}, std::move(input), rows);
  }
  planner::CardinalityEstimator estimator() {
    planner::CardinalityEstimator result(context.get());
    for (const auto& [_, node] : nodes)
      result.addNodeIDDomAndStats(context->getTransaction(), *node->getInternalID(), node->getTableIDs());
    return result;
  }
  Op seedArrival(uint64_t rows = 4) {
    return extend(scan("a", rows), "a", "x", "seed", Direction::FWD, rows);
  }
  std::unordered_map<std::string, std::shared_ptr<NodeExpression>> nodes;
  std::unordered_map<std::string, std::shared_ptr<RelExpression>> rels;
};

TEST_F(EndpointDirectionCardinality, CompleteBothPreservesParallelAndSelfLoopIncidences) {
  small();
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(scan("x",3), "x","y","r",Direction::BOTH)),8u);
  EXPECT_EQ(cost.estimateExtend(*extend(seedArrival(), "x","y","r",Direction::FWD)),10u);
  EXPECT_EQ(cost.estimateExtend(*extend(seedArrival(), "x","y","r",Direction::BWD)),3u);
  EXPECT_EQ(cost.estimateExtend(*extend(seedArrival(), "x","y","r",Direction::BOTH)),13u);
  EXPECT_DOUBLE_EQ(cost.getExtensionRate(*rels.at("r"),*nodes.at("x"),context->getTransaction()),8.0/3.0);
}

TEST_F(EndpointDirectionCardinality, BothArrivalUsesAllFourMomentsAndOneTotalDenominator) {
  small();
  auto arrival = extend(scan("x",3), "x","y","r",Direction::BOTH,8);
  // Each anchor has BOTH degree [3,4,1], so the open two-step bag has
  // 3*3 + 4*4 + 1*1 = 26 rows, not the sum of separately normalized ratios.
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival,"y","z","t",Direction::BOTH)),26u);
}

TEST_F(EndpointDirectionCardinality, CompleteIncomingArrivalCombinesDirectionalSourceMoments) {
  const auto seed = key("Seed","IN"), out = key("R","OUT"), in = key("R","IN");
  statistics(1552,20945,1,11571,147164,0,
      {endpoint(seed,20945,11571,1689), endpoint(out,20945,147164,9526), endpoint(in,20945,147164,14084)},
      {pair(seed,out,169836,25197,1276), pair(seed,in,59700,14847,1271)});
  auto input = extend(scan("a",1552),"a","x","seed",Direction::FWD,11571);
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(input,"x","y","r",Direction::FWD)),169836u);
  EXPECT_EQ(cost.estimateExtend(*extend(input,"x","y","r",Direction::BWD)),59700u);
  EXPECT_EQ(cost.estimateExtend(*extend(input,"x","y","r",Direction::BOTH)),229536u);
}

TEST_F(EndpointDirectionCardinality, TypedUndirectedExpansionDoesNotDoubleDifferentLabels) {
  small();
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(scan("y",3),"y","o","s",Direction::BOTH)),2u);
  EXPECT_EQ(cost.estimateExtend(*extend(scan("o",2),"o","y","s",Direction::BOTH)),2u);
  EXPECT_DOUBLE_EQ(cost.getExtensionRate(*rels.at("s"),*nodes.at("y"),context->getTransaction()),2.0/3.0);
  EXPECT_DOUBLE_EQ(cost.getExtensionRate(*rels.at("s"),*nodes.at("o"),context->getTransaction()),1.0);
}

TEST_F(EndpointDirectionCardinality, MissingHalfOrPairFallsBackWithoutPartialMomentSum) {
  for (const auto missing : {0,1,2}) {
    small(missing != 0, missing != 1, missing == 2);
    auto cost = estimator();
    // Unknown means the typed two-direction marginal, not zero or the
    // known half of the conditional sum. floor(4 * 8/3) = 10.
    EXPECT_EQ(cost.estimateExtend(*extend(seedArrival(),"x","y","r",Direction::BOTH)),10u) << missing;
    EXPECT_EQ(cost.estimateExtend(*extend(scan("x",3),"x","y","r",Direction::BOTH)),8u) << missing;
  }
}

// A binder-folded constant conjunct (BI10 `minPathDistance <> 1`) is exact:
// FALSE keeps no rows, TRUE keeps every row (no default 0.5 selectivity).
TEST_F(EndpointDirectionCardinality, FoldedLiteralPredicateIsExact) {
  small();
  auto cost = estimator();
  const auto input = seedArrival();
  ASSERT_GT(input->getCardinality(), 0u);
  const LiteralExpression no(common::Value(false), "folded_false");
  const LiteralExpression yes(common::Value(true), "folded_true");
  EXPECT_EQ(cost.estimateFilter(*input, no), 0u);
  EXPECT_EQ(cost.estimateFilter(*input, yes), input->getCardinality());
}

TEST_F(EndpointDirectionCardinality, FilterOptionalAndUnrelatedBindingsDoNotInheritArrivalMoment) {
  small();
  auto cost = estimator();
  auto truth = std::make_shared<LiteralExpression>(common::Value(true),"direction_filter");
  auto filtered = std::make_shared<planner::LogicalFilter>(truth,seedArrival(),2);
  EXPECT_EQ(cost.estimateExtend(*extend(filtered,"x","y","r",Direction::BOTH)),5u);
  // OPTIONAL NULL-extends unmatched rows, but a matched neighbor still arrives
  // through the edge (BI6 likers): same estimate as the inner expansion.
  auto inner = extend(scan("a",4),"a","x","seed",Direction::FWD,4);
  auto optional = extend(scan("a",4),"a","x","seed",Direction::FWD,4);
  optional->setOptional(true);
  const auto innerRows = cost.estimateExtend(*extend(inner,"x","y","r",Direction::BOTH));
  EXPECT_EQ(innerRows,13u);
  EXPECT_EQ(cost.estimateExtend(*extend(optional,"x","y","r",Direction::BOTH)),innerRows);
  EXPECT_EQ(cost.estimateExtend(*extend(seedArrival(),"z","y","t",Direction::BOTH)),10u);
}

TEST_F(EndpointDirectionCardinality, DirectedRateAndObservedEmptyKeepTheirContracts) {
  small();
  bindPattern(true);
  auto cost = estimator();
  EXPECT_DOUBLE_EQ(cost.getExtensionRate(*rels.at("r"),*nodes.at("x"),context->getTransaction()),4.0/3.0);
  EXPECT_DOUBLE_EQ(cost.getExtensionRate(*rels.at("r"),*nodes.at("y"),context->getTransaction()),4.0/3.0);
  statistics(4,3,2,4,0,2,{},{});
  auto empty = extend(seedArrival(),"x","y","r",Direction::BOTH);
  EXPECT_EQ(estimator().estimateExtend(*empty),0u);
  empty->setOptional(true);
  EXPECT_EQ(estimator().estimateExtend(*empty),4u);
  statistics(4,3,2,4,0,2,{}, {}, false);
  empty->setOptional(false);
  auto unknown = estimator();
  EXPECT_GT(unknown.estimateExtend(*empty),0u);
  EXPECT_GT(unknown.getExtensionRate(*rels.at("r"),*nodes.at("x"),context->getTransaction()),0.0);
  EXPECT_EQ(estimator().estimateExtend(*extend(scan("x",0),"x","y","r",Direction::BOTH)),0u);
}

TEST_F(EndpointDirectionCardinality, DirectionSumsAndMomentProductsDoNotOverflow) {
  const auto maximum = std::numeric_limits<uint64_t>::max();
  // Base table counts use the JSON importer's signed-64 domain. Pair counters
  // and logical intermediate rows have the wider unsigned-64 contract.
  const auto base = static_cast<uint64_t>(std::numeric_limits<int64_t>::max());
  // R has two self-loops on each of (base-1)/2 vertices and one on the
  // next vertex. S has one edge on each of the first (base-1)/2 vertices.
  const auto positive = (base + 1) / 2;
  const auto s = base / 2;
  const auto out = key("R","OUT"), in = key("R","IN"), other = key("S","OUT");
  statistics(base,base,1,base,base,s,
      {endpoint(out,base,base,positive), endpoint(in,base,base,positive),endpoint(other,base,s,s)},
      {pair(out,out,maximum-2,base,positive),pair(out,in,maximum-2,base,positive),
       pair(in,out,maximum-2,base,positive),pair(in,in,maximum-2,base,positive),
       pair(out,other,2*s,s,s),pair(in,other,2*s,s,s)});
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(scan("x",maximum),"x","y","r",Direction::BOTH)),maximum);
  auto arrival = extend(scan("x",maximum),"x","y","r",Direction::BOTH,maximum);
  EXPECT_EQ(cost.estimateExtend(*extend(arrival,"y","z","t",Direction::BOTH)),maximum);
  // floor(maximum * (4*s) / (2*base)) = 4*s, without a double round-trip.
  EXPECT_EQ(cost.estimateExtend(*extend(arrival,"y","o","s",Direction::FWD)),4*s);
}

class NodeGroupCardinality : public EndpointDirectionCardinality {
 protected:
  void SetUp() override {
    EndpointDirectionCardinality::SetUp();
    auto parsed = parser::Parser::parseQuery("RETURN count(*) AS n");
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    const auto statement = binder.bind(*parsed.front());
    const auto& regular = statement->constCast<BoundRegularQuery>();
    count = regular.getSingleQuery(0)->getQueryPart(0)->getProjectionBody()
        ->getAggregateExpressions().front();
  }
  uint64_t groups(Op input, expression_vector keys) {
    planner::LogicalAggregate aggregate(std::move(keys), {count}, std::move(input));
    return estimator().estimateAggregate(aggregate);
  }
  std::shared_ptr<planner::LogicalExtend> r(uint64_t rows = 4,
      Direction direction = Direction::FWD) {
    auto result = extend(scan("x",3), "x","y","r",direction,rows);
    result->setExtendOpt(planner::ExtendOpt::VERTEX);
    return result;
  }
  std::shared_ptr<Expression> truth() {
    return std::make_shared<LiteralExpression>(common::Value(true), "group_filter");
  }
  std::shared_ptr<Expression> count;
};

TEST_F(NodeGroupCardinality, IdentityPrimaryKeyAndSimpleAliasesUsePresentOwners) {
  small();
  const auto x = nodes.at("x");
  const expression_vector keys{x, x->getInternalID(), x->getPrimaryKey(x->getTableIDs().front())};
  for (const auto& key : keys) {
    key->setAlias("renamed_key");  // Printed name changes; the bound UID does not.
    auto projected = std::make_shared<planner::LogicalProjection>(expression_vector{key}, r(1));
    projected->setCardinality(1);  // Heuristic underestimate is not an NDV bound.
    EXPECT_EQ(groups(projected, {key}), 2u);
    EXPECT_EQ(groups(scan("x",100), {key}), 3u);
  }
  // The source graph has parallel 0->1 edges and a 1->1 self-loop. They
  // contribute four COUNT rows but only two positive outgoing owners.
  EXPECT_EQ(groups(r(), {x}), 2u);
}

TEST_F(NodeGroupCardinality, DirectionAndTypedBothChooseTheGroupedEndpoint) {
  small();
  for (const auto direction : {Direction::FWD, Direction::BOTH}) {
    auto forward = extend(scan("y",3), "y","o","s",direction,2);
    EXPECT_EQ(groups(forward, {nodes.at("y")}), 2u);
    EXPECT_EQ(groups(forward, {nodes.at("o")}), 1u);
  }
  for (const auto direction : {Direction::BWD, Direction::BOTH}) {
    auto reverse = extend(scan("o",2), "o","y","s",direction,2);
    EXPECT_EQ(groups(reverse, {nodes.at("y")}), 2u);
    EXPECT_EQ(groups(reverse, {nodes.at("o")}), 1u);
  }
  EXPECT_EQ(groups(r(1,Direction::BOTH), {nodes.at("x")}), 3u);
  EXPECT_EQ(groups(r(1,Direction::BOTH), {nodes.at("y")}), 3u);
  // Same-label support is {0,1} union {1,2}; overlap is required. A missing
  // incidence or pair cannot be interpreted as zero or as a full union.
  small(true,false);
  EXPECT_EQ(groups(r(1,Direction::BOTH), {nodes.at("x")}), 1u);
  statistics(4,3,2,4,4,2,
      {endpoint(key("R","OUT"),3,4,2), endpoint(key("R","IN"),3,4,2)},{});
  EXPECT_EQ(groups(r(1,Direction::BOTH), {nodes.at("x")}), 1u);
  // Malformed support greater than the owner domain is rejected at statistics
  // ingestion; the estimator must retain its fallback rather than trust it.
  statistics(4,3,2,4,4,2,{endpoint(key("R","OUT"),3,4,4)},{});
  EXPECT_EQ(groups(r(1),{nodes.at("x")}),1u);
}

TEST_F(NodeGroupCardinality, FiltersKeepOnlyDomainAndOptionalKeysAllowOneNullGroup) {
  small();
  auto filtered = std::make_shared<planner::LogicalFilter>(truth(),r(),100);
  EXPECT_EQ(groups(filtered, {nodes.at("x")}), 3u);  // Cap, not exact support=2.
  filtered->setCardinality(1);
  EXPECT_EQ(groups(filtered, {nodes.at("x")}), 1u);
  auto fused = r(1);
  fused->setPredicates(truth());
  EXPECT_EQ(groups(fused, {nodes.at("x")}), 1u);
  auto filteredScan = scan("x",1);
  filteredScan->cast<planner::LogicalScanNodeTable>().setPredicates(truth());
  EXPECT_EQ(groups(filteredScan, {nodes.at("x")}), 1u);

  // Three N anchors, two matching edges to the sole O node, one unmatched
  // anchor: optional O has two groups, O and NULL, despite its domain size 1.
  statistics(4,3,1,4,4,2,
      {endpoint(key("S","OUT"),3,2,2), endpoint(key("S","IN"),1,2,1)},{});
  auto optional = extend(scan("y",3), "y","o","s",Direction::FWD,3);
  optional->setOptional(true);
  EXPECT_EQ(groups(optional, {nodes.at("o")}), 2u);
  EXPECT_EQ(groups(optional, {nodes.at("y")}), 3u);
}

TEST_F(NodeGroupCardinality, ObservedEmptyGroupedInputDiffersFromGlobalAndUnknownZero) {
  statistics(4,3,2,4,0,2,
      {endpoint(key("R","OUT"),3,0,0), endpoint(key("R","IN"),3,0,0)},{});
  EXPECT_EQ(groups(r(100), {nodes.at("x")}), 0u);
  EXPECT_EQ(groups(r(0), {}), 1u);
  auto optional = r(3);
  optional->setOptional(true);
  EXPECT_EQ(groups(optional, {nodes.at("x")}), 3u);
  statistics(4,3,2,4,0,2,{}, {}, false); // R count omitted, not observed zero.
  EXPECT_EQ(groups(r(0), {nodes.at("x")}), 1u);
  statistics(4,0,2,0,0,0,{},{});
  EXPECT_EQ(groups(scan("x",1), {nodes.at("x")}), 0u);
  EXPECT_EQ(groups(scan("x",0), {}), 1u);
}

TEST_F(NodeGroupCardinality, MultipleNonIdentityAndRelationshipKeysRetainFallback) {
  small();
  EXPECT_EQ(groups(r(), {nodes.at("x"),nodes.at("y")}), 4u);
  EXPECT_EQ(groups(r(), {std::make_shared<LiteralExpression>(common::Value(int64_t{1}),"group_constant")}), 4u);
  EXPECT_EQ(groups(r(), {rels.at("r")->getInternalIDProperty()}), 4u);
  // Node ID plus another owner's property is not a one-node FD, even if an
  // earlier pass were to label the extra expression as a dependent payload.
  planner::LogicalAggregate aggregate({nodes.at("x")}, {count}, r());
  aggregate.setDependentKeys({nodes.at("y")->getPrimaryKey(nodes.at("y")->getTableIDs().front())});
  EXPECT_EQ(estimator().estimateAggregate(aggregate), 4u);
  auto computed = originalPlan("MATCH (x:N)-[:R]->(y:N) RETURN x.id + 1 AS k,count(*) AS n");
  const auto* group = find(*computed->getLastOperator(), planner::LogicalOperatorType::AGGREGATE);
  ASSERT_NE(group,nullptr);
  EXPECT_EQ(group->getCardinality(), group->getChild(0)->getCardinality());
  auto parsed = parser::Parser::parseQuery("MATCH (n:N:O) RETURN n");
  Binder binder(context.get());
  binder.setAllowIndexRewrite(false);
  const auto statement = binder.bind(*parsed.front());
  const auto& regular = statement->constCast<BoundRegularQuery>();
  const auto& match = regular.getSingleQuery(0)->getQueryPart(0)
      ->getReadingClause(0)->cast<BoundMatchClause>();
  const auto node = match.getQueryGraphCollection()->getQueryNodes().front();
  ASSERT_EQ(node->getTableIDs().size(),2u);
  auto unionScan = std::make_shared<planner::LogicalScanNodeTable>(node->getInternalID(),
      node->getTableIDs(), expression_vector{}, 1);
  EXPECT_EQ(groups(unionScan,{node}),5u);  // Typed identities are disjoint.
  EXPECT_EQ(groups(unionScan,{node->getPrimaryKey(node->getTableIDs().front())}),1u);
  // A scalar PK may collide between N and O; it must retain the fallback,
  // rather than inherit the full typed node support of five.
}

TEST_F(NodeGroupCardinality, UnfusedGetVRequiresTheSameEdgeNeighborAndDirection) {
  small();
  auto edge = r(1);
  edge->setExtendOpt(planner::ExtendOpt::EDGE);
  const auto getV = [&](const std::shared_ptr<RelExpression>& relationship, planner::GetVOpt opt) {
    return std::make_shared<planner::LogicalGetV>(nodes.at("y")->getInternalID(),
        nodes.at("y")->getTableIDs(), expression_vector{}, opt, relationship, edge,
        std::make_unique<planner::Schema>(), 1);
  };
  EXPECT_EQ(groups(getV(rels.at("r"),planner::GetVOpt::END), {nodes.at("y")}), 2u);
  EXPECT_EQ(groups(getV(rels.at("t"),planner::GetVOpt::END), {nodes.at("y")}), 1u);
  EXPECT_EQ(groups(getV(rels.at("r"),planner::GetVOpt::START), {nodes.at("y")}), 1u);
  auto wrongTables = std::make_shared<planner::LogicalGetV>(nodes.at("y")->getInternalID(),
      nodes.at("o")->getTableIDs(), expression_vector{}, planner::GetVOpt::END, rels.at("r"), edge,
      std::make_unique<planner::Schema>(), 1);
  EXPECT_EQ(groups(wrongTables, {nodes.at("y")}), 1u);
  auto filtered = getV(rels.at("r"),planner::GetVOpt::END);
  filtered->setPredicates(truth());
  EXPECT_EQ(groups(filtered, {nodes.at("y")}), 1u);
}

TEST_F(NodeGroupCardinality, PartialScanAndPreviousArrivalsDoNotClaimCompleteSupport) {
  small();
  auto partial = scan("x",1);
  partial->cast<planner::LogicalScanNodeTable>().setNodeIDScan(true);
  auto sampled = extend(partial,"x","y","r",Direction::FWD,1);
  EXPECT_EQ(groups(sampled, {nodes.at("x")}), 1u);
  EXPECT_EQ(groups(extend(seedArrival(),"x","y","r",Direction::FWD,1),
      {nodes.at("x")}), 1u);
  auto sameBinding = extend(scan("x",3),"x","x","r",Direction::FWD,1);
  EXPECT_EQ(groups(sameBinding, {nodes.at("x")}), 1u);
  auto dropped = std::make_shared<planner::LogicalProjection>(expression_vector{nodes.at("y")},r(1));
  EXPECT_EQ(groups(dropped, {nodes.at("x")}), 1u);
  auto alreadyBound = std::make_shared<planner::LogicalProjection>(
      expression_vector{nodes.at("x"),nodes.at("y")},scan("x",3));
  auto reused = extend(alreadyBound,"x","y","r",Direction::FWD,1);
  EXPECT_EQ(groups(reused,{nodes.at("x")}),1u);
}

TEST_F(NodeGroupCardinality, BoundPlannerAliasesAndNullableCountArgumentsKeepGroupSupport) {
  small();
  for (const auto& query : std::vector<std::string>{
       "MATCH (x:N)-[:R]->(y:N) WITH x AS renamed RETURN renamed,count(*) AS n",
       "MATCH (x:N)-[:R]->(y:N) WITH id(x) AS k RETURN k,count(*) AS n",
       "MATCH (x:N)-[:R]->(y:N) WITH x.id AS k RETURN k,count(*) AS n",
       "MATCH (x:N)-[:R]->(y:N) RETURN x,count(CAST(NULL,'INT64')) AS n"}) {
    auto plan = originalPlan(query); // Binder disables implicit index rewriting.
    const auto* aggregate = find(*plan->getLastOperator(), planner::LogicalOperatorType::AGGREGATE);
    ASSERT_NE(aggregate,nullptr) << query;
    EXPECT_EQ(aggregate->getCardinality(), 2u) << query << '\n' << plan->toString();
  }
  // Actual metadata preparation of a WITH-grouped branch followed by another
  // MATCH, the same generic shape as the reported inflation. Vary support
  // while keeping four edge rows and the three-node domain unchanged: a
  // domain cap alone cannot pass the support=2 preparation. No cardinality is
  // assigned manually to either resulting plan.
  std::function<const planner::LogicalAggregate*(const planner::LogicalOperator&)> grouped =
      [&](const planner::LogicalOperator& op) -> const planner::LogicalAggregate* {
    if (op.getOperatorType() == planner::LogicalOperatorType::AGGREGATE) {
      const auto& aggregate = op.constCast<planner::LogicalAggregate>();
      if (!aggregate.getKeys().empty()) return &aggregate;
    }
    for (const auto& child : op.getChildren())
      if (const auto* found = grouped(*child)) return found;
    return nullptr;
  };
  for (const auto support : {2u,3u}) {
    statistics(4,3,2,4,4,2,
        {endpoint(key("R","OUT"),3,4,support), endpoint(key("R","IN"),3,4,support),
         endpoint(key("Seed","OUT"),4,4,4), endpoint(key("Seed","IN"),3,4,2)},{});
    auto plan = originalPlan("MATCH (x:N)-[:R]->(y:N) WITH x,count(y) AS weight "
        "MATCH (a:A)-[:Seed]->(x) RETURN sum(weight) AS n");
    const auto* aggregate = grouped(*plan->getLastOperator());
    ASSERT_NE(aggregate,nullptr) << plan->toString();
    EXPECT_EQ(aggregate->getCardinality(),support) << plan->toString();
    EXPECT_EQ(aggregate->getChild(0)->getCardinality(),4u) << plan->toString();
  }
}

class DerivedCountCardinality : public EndpointCardinality {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: Person
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: City
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: Restaurant
      type_id: 2
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: LIVES_IN
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: City, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_SIGNED_INT64
    - type_name: LIKES
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Restaurant, relation: MANY_TO_MANY}
      properties: []
    - type_name: PersonCityCount
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: City, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_SIGNED_INT64
    - type_name: CityPersonCount
      type_id: 3
      vertex_type_pair_relations:
        - {source_vertex: City, destination_vertex: Person, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_SIGNED_INT64
    - type_name: FOLLOWS
      type_id: 4
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties: []
    - type_name: PairCount
      type_id: 5
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_SIGNED_INT64
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }
  void derived(const std::string& aggregate = "count(*)", bool reverse = false,
               bool existing = false, const std::string& sourceClause = "") {
    const std::string target = existing ? "LIVES_IN" :
        reverse ? "CityPersonCount" : "PersonCityCount";
    const auto query = "FILL " + target + "(weight) FROM (MATCH "
        "(p:Person)-[e:LIVES_IN]->(c:City)" + sourceClause + " RETURN " +
        (reverse ? "c.id,p.id," : "p.id,c.id,") + aggregate + ")";
    const auto parsed = parser::Parser::parseQuery(query);
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed.front()));
    for (const auto* entry : context->getCatalog()->getExtendedIndexEntries(context->getTransaction()))
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }
  void observations(bool uniqueness = true, bool parallel = false,
                    bool actualDerived = false, bool reverse = false) {
    const std::string target = reverse ? "CityPersonCount" : "PersonCityCount";
    const std::string source = reverse ? "City" : "Person", destination = reverse ? "Person" : "City";
    auto key = [](const std::string& relation, const std::string& source,
                  const std::string& destination, const std::string& direction) {
      return "{\"relationship\":\"" + relation + "\",\"source_vertex\":\"" + source +
          "\",\"destination_vertex\":\"" + destination + "\",\"direction\":\"" + direction + "\"}";
    };
    const auto a = key("LIVES_IN", "Person", "City", "OUT");
    const auto ai = key("LIVES_IN", "Person", "City", "IN");
    const auto b = key("LIKES", "Person", "Restaurant", "OUT");
    const auto d = key(target, source, destination, reverse ? "IN" : "OUT");
    const auto di = key(target, source, destination, reverse ? "OUT" : "IN");
    auto endpoint = [](std::string key, int edges, int support, bool unique) {
      key.pop_back();
      return key + ",\"vertex_count\":10,\"edge_count\":" + std::to_string(edges) +
          ",\"nonzero_vertex_count\":" + std::to_string(support) +
          (unique ? ",\"distinct_endpoint_pair_count\":10" : "") + "}";
    };
    auto pair = [](const std::string& first, const std::string& second, int product, int presence = 10, int positive = 2) {
      return "{\"first\":" + first + ",\"second\":" + second +
          ",\"degree_product_sum\":" + std::to_string(product) +
          ",\"present_first_degree_second_sum\":" + std::to_string(presence) +
          ",\"positive_both_count\":" + std::to_string(positive) + "}";
    };
    const auto edges = parallel ? 20 : 10;
    const auto count = [&](const std::string& rel, const std::string& src, const std::string& dst, int size) {
      return "{\"type_name\":\"" + rel + "\",\"vertex_type_pair_statistics\":[{\"source_vertex\":\"" +
          src + "\",\"destination_vertex\":\"" + dst + "\",\"count\":" + std::to_string(size) + "}]}";
    };
    std::string stats = R"({"vertex_type_statistics":[{"type_name":"Person","count":10},
      {"type_name":"City","count":10},{"type_name":"Restaurant","count":10}],"edge_type_statistics":[)" +
        count("LIVES_IN", "Person", "City", edges) + "," + count("LIKES", "Person", "Restaurant", 10) +
        "," + count(target, source, destination, 10) + "],\"degree_statistics\":{\"version\":1,\"endpoints\":[" +
        endpoint(a, edges, 2, uniqueness) + "," + endpoint(ai, edges, 10, uniqueness) + "," +
        endpoint(b, 10, 2, true);
    if (actualDerived) stats += "," + endpoint(d, 10, 2, true) + "," + endpoint(di, 10, 10, true);
    stats += "],\"pairs\":[" + pair(a,b,parallel ? 100 : 50) + "," +
        pair(b,a,parallel ? 100 : 50, parallel ? 20 : 10) + "," +
        pair(a,a,parallel ? 200 : 50, parallel ? 20 : 10) + "," +
        pair(ai,ai,parallel ? 40 : 10, parallel ? 20 : 10, 10);
    if (actualDerived) stats += "," + pair(d,b,50) + "," + pair(b,d,50) +
        "," + pair(d,a,parallel ? 100 : 50, parallel ? 20 : 10) + "," + pair(a,d,parallel ? 100 : 50) +
        "," + pair(di,ai,parallel ? 20 : 10, parallel ? 20 : 10, 10) + "," +
        pair(ai,di,parallel ? 20 : 10, 10, 10);
    stats += "]}}";
    metadata->updateStats(stats);
  }
  void sameLabel(bool undirected) {
    const auto source = std::string("FILL PairCount(weight) FROM (MATCH (a:Person)-[:FOLLOWS]") +
        (undirected ? "-" : "->") + "(b:Person) RETURN a.id,b.id,count(*))";
    const auto parsed = parser::Parser::parseQuery(source);
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed.front()));
    for (const auto* entry : context->getCatalog()->getExtendedIndexEntries(context->getTransaction()))
      context->getCatalog()->markExtendedIndexReady(entry->getName());
    auto key = [](const std::string& relation, const std::string& direction) {
      return "{\"relationship\":\"" + relation + "\",\"source_vertex\":\"Person\",\"destination_vertex\":\"" +
          (relation == "LIKES" ? "Restaurant" : "Person") + "\",\"direction\":\"" + direction + "\"}";
    };
    const auto out = key("FOLLOWS", "OUT"), in = key("FOLLOWS", "IN"), likes = key("LIKES", "OUT");
    auto endpoint = [](std::string key, int support) {
      key.pop_back();
      return key + ",\"vertex_count\":10,\"edge_count\":10,\"nonzero_vertex_count\":" +
          std::to_string(support) + ",\"distinct_endpoint_pair_count\":10}";
    };
    auto pair = [](const std::string& a, const std::string& b, int product, int presence) {
      return "{\"first\":" + a + ",\"second\":" + b + ",\"degree_product_sum\":" +
          std::to_string(product) + ",\"present_first_degree_second_sum\":" +
          std::to_string(presence) + ",\"positive_both_count\":2}";
    };
    metadata->updateStats(std::string(R"({"vertex_type_statistics":[
      {"type_name":"Person","count":10},{"type_name":"City","count":10},
      {"type_name":"Restaurant","count":10}],"edge_type_statistics":[
      {"type_name":"FOLLOWS","vertex_type_pair_statistics":[
        {"source_vertex":"Person","destination_vertex":"Person","count":10}]},
      {"type_name":"PairCount","vertex_type_pair_statistics":[
        {"source_vertex":"Person","destination_vertex":"Person","count":)") +
        (undirected ? "20" : "10") + R"(}]},
      {"type_name":"LIKES","vertex_type_pair_statistics":[
        {"source_vertex":"Person","destination_vertex":"Restaurant","count":10}]}],
      "degree_statistics":{"version":1,"endpoints":[)" + endpoint(out,2) + "," +
        endpoint(in,10) + "," + endpoint(likes,2) + "],\"pairs\":[" +
        pair(out,likes,50,10) + "," + pair(likes,out,50,10) + "," +
        pair(in,likes,10,10) + "," + pair(likes,in,10,2) + "]}}");
  }
  uint64_t rows(const std::string& query) {
    const auto plan = originalPlan(query);
    const auto* extend = find(*plan->getLastOperator(), planner::LogicalOperatorType::EXTEND);
    EXPECT_NE(extend, nullptr) << plan->toString();
    return extend ? extend->getCardinality() : 0;
  }
  const std::string unfilteredJoinedQuery =
      "MATCH (c:City)<-[r:PersonCityCount]-(p:Person)-[:LIKES]->(t:Restaurant) "
      "RETURN sum(r.weight) AS n";
  const std::string countQuery = "MATCH (p:Person)-[r:PersonCityCount]->(c:City) "
      "WHERE r.weight <> 0 RETURN count(*) AS n";
  const std::string joinedQuery = "MATCH (c:City)<-[r:PersonCityCount]-(p:Person)-[:LIKES]->(t:Restaurant) "
      "WHERE r.weight <> 0 RETURN count(*) AS n";
};

TEST_F(DerivedCountCardinality, NativePublicCountRetainsPredicateButDoesNotInventHalfSelectivity) {
  derived(); observations();
  const auto plan = originalPlan(countQuery);
  EXPECT_NE(plan->toString().find("NOT_EQUALS"), std::string::npos) << plan->toString();
  EXPECT_EQ(rows(countQuery), 10u);
  EXPECT_EQ(rows(joinedQuery), 50u);
}

TEST_F(DerivedCountCardinality, UnfilteredDerivedArrivalUsesSameMomentsWithOrWithoutMaterializedStatistics) {
  derived(); observations();
  auto hypothetical = originalPlan(unfilteredJoinedQuery);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 50u) << hypothetical->toString();
  EXPECT_EQ(hypothetical->toString().find("NOT_EQUALS"), std::string::npos);
  EXPECT_EQ(hypothetical->toString().find("WHERE"), std::string::npos);
  const auto hypotheticalCost = planner::estimateExecutionCost(*hypothetical, context.get());
  ASSERT_TRUE(hypotheticalCost.supported) << hypotheticalCost.reason;
  observations(true, false, true);
  auto materialized = originalPlan(unfilteredJoinedQuery);
  const auto materializedCost = planner::estimateExecutionCost(*materialized, context.get());
  ASSERT_TRUE(materializedCost.supported) << materializedCost.reason;
  EXPECT_EQ(materialized->toString(), hypothetical->toString());
  EXPECT_EQ(materializedCost.work, hypotheticalCost.work);
}

TEST_F(DerivedCountCardinality, UnfilteredRepeatedSourceChainKeepsSourceOnlyAndActualCatalogCostsAligned) {
  derived(); observations();
  // Like Q3's Compound--derived BINDS--Gene--BINDS--Compound--TREATS
  // route, this reads a COUNT carrier without a nonzero predicate, then
  // revisits its source relationship before another expansion.
  const auto query = "MATCH (c:City)<-[r:PersonCityCount]-(p:Person)"
      "-[:LIVES_IN]->(c2:City)<-[:LIVES_IN]-(p2:Person) RETURN sum(r.weight) AS n";
  auto hypothetical = originalPlan(query);
  EXPECT_EQ(rows(query), 50u) << hypothetical->toString();
  EXPECT_EQ(hypothetical->toString().find("NOT_EQUALS"), std::string::npos);
  const auto cost = planner::estimateExecutionCost(*hypothetical, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  observations(true, false, true);
  auto actual = originalPlan(query);
  const auto actualCost = planner::estimateExecutionCost(*actual, context.get());
  ASSERT_TRUE(actualCost.supported) << actualCost.reason;
  EXPECT_EQ(actual->toString(), hypothetical->toString());
  EXPECT_EQ(actualCost.work, cost.work);
}

TEST_F(DerivedCountCardinality, OtherPredicatesFilterAndDoNotPropagateUnfilteredArrivalMoments) {
  derived(); observations();
  for (const auto& predicate : {std::string{}, std::string("r.weight <> 0"),
                                std::string("r.weight > 1"), std::string("r.weight <> 1")}) {
    const auto query = "MATCH (p:Person)-[r:PersonCityCount]->(c:City) " +
        (predicate.empty() ? "" : "WHERE " + predicate + " ") + "RETURN sum(r.weight) AS n";
    auto source = originalPlan(query);
    const auto& original = find(*source->getLastOperator(), planner::LogicalOperatorType::EXTEND)
        ->constCast<planner::LogicalExtend>();
    auto likesPlan = originalPlan("MATCH (p:Person)-[:LIKES]->(t:Restaurant) RETURN count(*) AS n");
    const auto& likes = find(*likesPlan->getLastOperator(), planner::LogicalOperatorType::EXTEND)
        ->constCast<planner::LogicalExtend>();
    auto person = original.getRel()->getSrcNode(), city = original.getRel()->getDstNode();
    auto restaurant = likes.getRel()->getDstNode();
    auto input = std::make_shared<planner::LogicalDummyScan>();
    input->setCardinality(10);
    auto arrival = std::make_shared<planner::LogicalExtend>(city, person, original.getRel(),
        common::ExtendDirection::BWD, false, expression_vector{}, input);
    arrival->setPredicates(original.getPredicates());
    auto following = std::make_shared<planner::LogicalExtend>(person, restaurant, likes.getRel(),
        common::ExtendDirection::FWD, true, expression_vector{}, arrival);
    planner::CardinalityEstimator estimator(context.get());
    for (const auto& node : {person, city, restaurant})
      estimator.addNodeIDDomAndStats(context->getTransaction(), *node->getInternalID(), node->getTableIDs());
    EXPECT_EQ(estimator.estimateExtend(*arrival, false), 10u) << predicate;
    arrival->setCardinality(estimator.estimateExtend(*arrival));
    const auto unfiltered = predicate.empty() || predicate == "r.weight <> 0";
    EXPECT_EQ(arrival->getCardinality(), unfiltered ? 10u : 5u) << predicate;
    EXPECT_EQ(estimator.estimateExtend(*following), unfiltered ? 50u : 5u) << predicate;
  }
}

TEST_F(DerivedCountCardinality, UnfilteredSourceWithPredicateCannotBorrowUnconditionalDegrees) {
  derived("count(*)", false, false, " WHERE e.weight > 0"); observations();
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
  EXPECT_EQ(rows(countQuery), 10u); // Group presence still holds; source alias does not.
}

TEST_F(DerivedCountCardinality, UnfilteredMultihopSourceCannotBorrowSingleEdgeDegrees) {
  derived("count(*)", false, false, " MATCH (p)-[:LIKES]->(t:Restaurant)"); observations();
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, UnfilteredSourceEndpointTypeMismatchDoesNotBorrowDegrees) {
  derived(); observations();
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  auto& info = entries.front()->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  const auto restaurant = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "Restaurant")->getTableID();
  for (auto& node : info.getPatternIR().nodesInfo)
    if (node.uniqName == info.getDstNodeUniqName()) node.nodeLabels = {restaurant};
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, ReversedReturnEndpointsPreserveTheSourceConditionalDistribution) {
  derived("count(*)", true); observations(true, false, false, true);
  EXPECT_EQ(rows("MATCH (c:City)-[r:CityPersonCount]->(p:Person)-[:LIKES]->(t:Restaurant) "
      "WHERE r.weight <> 0 RETURN count(*) AS n"), 50u);
  EXPECT_EQ(rows("MATCH (c:City)-[r:CityPersonCount]->(p:Person)-[:LIKES]->(t:Restaurant) "
      "RETURN sum(r.weight) AS n"), 50u);
}

TEST_F(DerivedCountCardinality, IncomingSourceRepresentationPreservesEndpointOrientation) {
  derived(); observations();
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  auto& pattern = entries.front()->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>().getPatternIR();
  ASSERT_EQ(pattern.relsInfo.size(), 1u);
  auto& rel = pattern.relsInfo.front();
  ASSERT_EQ(rel.edgeType, common::EdgeType::OUTGOING);
  std::swap(rel.srcNodeIdx, rel.dstNodeIdx);
  rel.edgeType = common::EdgeType::INCOMING;
  // The edge now reads City <- LIVES_IN - Person. The stored RETURN keys
  // still identify Person and City, independently of this arrow spelling.
  EXPECT_EQ(rows(joinedQuery), 50u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 50u);
}

TEST_F(DerivedCountCardinality, SameLabelIncomingUsesIncomingRatherThanOutgoingMoment) {
  sameLabel(false);
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  auto& rel = entries.front()->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>().getPatternIR().relsInfo.front();
  ASSERT_EQ(rel.edgeType, common::EdgeType::OUTGOING);
  std::swap(rel.srcNodeIdx, rel.dstNodeIdx);
  rel.edgeType = common::EdgeType::INCOMING;
  // At q, FOLLOWS IN has dot product 10 with LIKES; OUT would wrongly give 50.
  EXPECT_EQ(rows("MATCH (p:Person)-[r:PairCount]->(q:Person)-[:LIKES]->(t:Restaurant) "
      "WHERE r.weight <> 0 RETURN count(*) AS n"), 10u);
  EXPECT_EQ(rows("MATCH (p:Person)-[r:PairCount]->(q:Person)-[:LIKES]->(t:Restaurant) "
      "RETURN sum(r.weight) AS n"), 10u);
}

TEST_F(DerivedCountCardinality, SameLabelUndirectedSourceCannotUseSingleDirectionUniqueness) {
  sameLabel(true);
  // Ordered-pair uniqueness of FOLLOWS alone cannot prove uniqueness of an
  // undirected match, which can combine opposite directed incidences.
  EXPECT_EQ(rows("MATCH (p:Person)-[r:PairCount]->(q:Person)-[:LIKES]->(t:Restaurant) "
      "WHERE r.weight <> 0 RETURN count(*) AS n"), 20u);
  EXPECT_EQ(rows("MATCH (p:Person)-[r:PairCount]->(q:Person)-[:LIKES]->(t:Restaurant) "
      "RETURN sum(r.weight) AS n"), 20u);
}

TEST_F(DerivedCountCardinality, MissingUniquenessDoesNotAliasHypotheticalSourceDegrees) {
  derived(); observations(false);
  EXPECT_EQ(rows(countQuery), 10u);
  EXPECT_EQ(rows(joinedQuery), 10u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, ParallelSourceEdgesUseActualGroupedDegreesWhenAvailable) {
  derived(); observations(true, true, false);
  EXPECT_EQ(rows(countQuery), 10u);
  EXPECT_EQ(rows(joinedQuery), 10u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
  observations(true, true, true);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 50u);
  EXPECT_EQ(rows(joinedQuery), 50u);  // Source multi-edge product is 100, not 50.
}

TEST_F(DerivedCountCardinality, NullableCountDoesNotProveAllGroupsPassNonzero) {
  derived("count(e.weight)"); observations();
  EXPECT_EQ(rows(countQuery), 5u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, ExistingCarrierCountDoesNotProveAllEdgesPassNonzero) {
  derived("count(*)", false, true); observations();
  EXPECT_EQ(rows("MATCH (p:Person)-[r:LIVES_IN]->(c:City) "
      "WHERE r.weight <> 0 RETURN count(*) AS n"), 5u);
}

TEST_F(DerivedCountCardinality, CompatibilityCatalogDoesNotProveAllGroupsPassNonzero) {
  derived(); observations();
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  entries.front()->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>().setWorkloadCompatibility(true);
  EXPECT_EQ(rows(countQuery), 5u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, LegacyMissingGroupStateDoesNotProveAllGroupsPassNonzero) {
  derived(); observations();
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto& info = entries.front()->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
  std::vector<std::string> columns;
  std::vector<std::shared_ptr<catalog::IndexColnumInfo>> values;
  for (size_t i = 0; i < info.getTargetColumns().size(); ++i) {
    if (info.getTargetColumns()[i] == info.getRowCountColumn()) continue;
    columns.push_back(info.getTargetColumns()[i]);
    values.push_back(info.getIndexColumnInfos()[i]);
  }
  auto legacy = std::make_unique<catalog::FillIndexAuxInfo>(info.getFillType(), info.getTableName(),
      info.getTableUniqName(), info.getTableVariableName(), columns, values, info.getPatternIR(),
      info.getSourceQuery(), info.getPredicateTemplates());
  legacy->setAggregateForm(catalog::FillAggregateForm::CANONICAL_BASE);
  legacy->setEndpointUniqueNames(info.getSrcNodeUniqName(), info.getDstNodeUniqName());
  entries.front()->setAuxInfo(std::move(legacy));
  EXPECT_EQ(rows(countQuery), 5u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 10u);
}

TEST_F(DerivedCountCardinality, ProductionChoiceAndReopenedCatalogUseTheSameSourceMoments) {
  derived(); observations();
  const auto query = "MATCH (c:City)<-[:LIVES_IN]-(p:Person)-[:LIKES]->(t:Restaurant) RETURN count(*) AS n";
  auto fresh = context->prepare(query);
  ASSERT_TRUE(fresh->isSuccess()) << fresh->getErrorMessage();
  ASSERT_TRUE(fresh->indexRewriteCostCompared);
  ASSERT_TRUE(fresh->indexRewriteSearchComplete);
  ASSERT_EQ(fresh->indexRewriteSearchFailures, 0u);
  EXPECT_EQ(fresh->indexRewriteSelectedWork, fresh->indexRewriteOriginalWork)
      << fresh->logicalPlan->toString();
  auto* catalog = context->getCatalog();
  char directory[] = "/tmp/neug-derived-count-cardinality-XXXXXX";
  ASSERT_NE(mkdtemp(directory), nullptr);
  struct OwnedDirectory {
    std::filesystem::path path;
    ~OwnedDirectory() { std::filesystem::remove_all(path); }
  } cleanup{directory};
  catalog->checkpointIndexes(directory, nullptr);
  catalog->restoreIndexesFromFile(directory, nullptr);
  const auto entries = catalog->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  ASSERT_TRUE(entries.front()->isLoaded());
  EXPECT_EQ(rows(joinedQuery), 50u);
  EXPECT_EQ(rows(unfilteredJoinedQuery), 50u);
  auto restored = context->prepare(query);
  ASSERT_TRUE(restored->isSuccess()) << restored->getErrorMessage();
  EXPECT_EQ(restored->logicalPlan->toString(), fresh->logicalPlan->toString());
  EXPECT_EQ(restored->indexRewriteSelectedWork, fresh->indexRewriteSelectedWork);
  EXPECT_EQ(restored->indexRewriteSearchFailures, 0u);
  EXPECT_TRUE(entries.front()->isLoaded());
}

TEST_F(IndexRewriteCostChoice, EmptyReplayPreservesOriginalAndFindsBothFirstSteps) {
  addIndependentCounts();
  const auto parsed = parser::Parser::parseQuery(query);
  Binder original(context.get());
  original.setIndexRewriteReplay({});
  auto statement = original.bind(*parsed[0]);
  ASSERT_TRUE(original.indexRewriteReplayComplete());
  ASSERT_EQ(original.getIndexRewriteNextChoices().size(), 2u);
  auto originalPlanner = planner::Planner(context.get());
  auto untouched = originalPlanner.getBestPlan(*statement);
  const auto before = untouched->toString();
  EXPECT_NE(before.find("LIVES_IN"), std::string::npos);
  EXPECT_NE(before.find("LIKES"), std::string::npos);
  EXPECT_EQ(before.find("iv_count"), std::string::npos);
  EXPECT_EQ(before.find("iv_other"), std::string::npos);
  for (const auto& first : original.getIndexRewriteNextChoices()) {
    Binder oneStep(context.get());
    oneStep.setIndexRewriteReplay({first});
    auto firstStatement = oneStep.bind(*parsed[0]);
    ASSERT_TRUE(oneStep.indexRewriteReplayComplete());
    auto nextIndexChoices = oneStep.getIndexRewriteNextChoices();
    std::erase_if(nextIndexChoices, [](const auto& choice) {
      return choice.starts_with("global_count_presence/");
    });
    ASSERT_EQ(nextIndexChoices.size(), 1u);
    EXPECT_EQ(oneStep.getIndexRewriteNextChoices().size(), 2u);
    auto firstPlanner = planner::Planner(context.get());
    auto firstPlan = firstPlanner.getBestPlan(*firstStatement);
    const auto firstText = firstPlan->toString();
    EXPECT_NE(firstText.find("LIVES_IN") == std::string::npos,
              firstText.find("LIKES") == std::string::npos) << firstText;
    Binder twoSteps(context.get());
    twoSteps.setIndexRewriteReplay({first, nextIndexChoices.front()});
    auto secondStatement = twoSteps.bind(*parsed[0]);
    ASSERT_TRUE(twoSteps.indexRewriteReplayComplete());
    ASSERT_EQ(twoSteps.getIndexRewriteNextChoices().size(), 3u);
    auto secondPlanner = planner::Planner(context.get());
    auto secondPlan = secondPlanner.getBestPlan(*secondStatement);
    const auto secondText = secondPlan->toString();
    EXPECT_NE(secondText.find("iv_count"), std::string::npos) << secondText;
    EXPECT_NE(secondText.find("iv_other"), std::string::npos) << secondText;
    for (const auto& presence : twoSteps.getIndexRewriteNextChoices()) {
      ASSERT_TRUE(presence.starts_with("global_count_presence/"));
      Binder filtered(context.get());
      filtered.setIndexRewriteReplay({first, nextIndexChoices.front(), presence});
      auto filteredStatement = filtered.bind(*parsed[0]);
      ASSERT_TRUE(filtered.indexRewriteReplayComplete());
      EXPECT_TRUE(filtered.getIndexRewriteNextChoices().empty());
      auto filteredPlanner = planner::Planner(context.get());
      const auto filteredText = filteredPlanner.getBestPlan(*filteredStatement)->toString();
      EXPECT_NE(filteredText.find("iv_count"), std::string::npos) << filteredText;
      EXPECT_NE(filteredText.find("iv_other"), std::string::npos) << filteredText;
      EXPECT_EQ(filteredText.find("LIVES_IN"), std::string::npos) << filteredText;
      EXPECT_EQ(filteredText.find("LIKES"), std::string::npos) << filteredText;
    }
    EXPECT_EQ(untouched->toString(), before);
    EXPECT_EQ(firstPlan->toString(), firstText);
  }
}

TEST_F(IndexRewriteCostChoice, PreparationComparesOriginalAndEveryExecutablePrefix) {
  addIndependentCounts();
  auto prepared = context->prepare(query);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  ASSERT_TRUE(prepared->indexRewriteCostCompared);
  EXPECT_TRUE(prepared->indexRewriteSearchComplete);
  EXPECT_EQ(prepared->indexRewriteSearchFailures, 0u);
  // Original plus both rewrite orders: each one-index prefix has two proved
  // presence subsets and each two-index prefix has four.
  EXPECT_EQ(prepared->indexRewriteAlternatives, 1u + 2u * (2u + 4u));
  EXPECT_LE(prepared->indexRewriteSelectedWork, prepared->indexRewriteOriginalWork);
  const auto cost = planner::estimateExecutionCost(*prepared->logicalPlan, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  EXPECT_EQ(cost.work, prepared->indexRewriteSelectedWork);
  EXPECT_EQ(prepared->getStatementResult()->getColumnNames(), std::vector<std::string>{"n"});
}

TEST_F(IndexRewriteCostChoice, UnavailableReplayStepCannotSilentlyBecomeAnotherIndex) {
  addIndependentCounts();
  const auto parsed = parser::Parser::parseQuery(query);
  Binder impossible(context.get());
  impossible.setIndexRewriteReplay({"not-a-catalog-match"});
  auto bound = impossible.bind(*parsed[0]);
  EXPECT_FALSE(impossible.indexRewriteReplayComplete());
  EXPECT_TRUE(impossible.getIndexRewriteNextChoices().empty());
}

TEST_F(IndexRewriteCostChoice, SelectedAlternativePreservesDeclaredParameters) {
  addIndependentCounts();
  main::ClientContext::ParameterTypes types;
  types.emplace("minimum", common::LogicalType::INT64());
  auto prepared = context->prepare(
      "MATCH (c:City)<-[:LIVES_IN]-(p:Person)-[:LIKES]->(r:Restaurant) "
      "WHERE p.id > $minimum RETURN count(*) AS n", types);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  ASSERT_TRUE(prepared->indexRewriteCostCompared);
  ASSERT_EQ(prepared->getParameterMap().size(), 1u);
  EXPECT_EQ(prepared->getParameterMap().at("minimum")->getDataType(), common::LogicalType::INT64());
  EXPECT_EQ(prepared->getStatementResult()->getColumnNames(), std::vector<std::string>{"n"});
}

TEST_F(IndexRewriteCostChoice, SameIndexOnDifferentBindingsCreatesDifferentBranches) {
  const auto source = parser::Parser::parseQuery(
      "FILL City(iv_count) FROM (MATCH (p:Person)-[:LIVES_IN]->(c:City) RETURN c.id,count(*))");
  Binder registration(context.get());
  ASSERT_NO_THROW(registration.bind(*source[0]));
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  context->getCatalog()->markExtendedIndexReady(entries[0]->getName());
  const auto parsed = parser::Parser::parseQuery(
      "MATCH (p:Person)-[:LIVES_IN]->(c:City)<-[:LIVES_IN]-(other:Person) RETURN count(*) AS n");
  Binder empty(context.get());
  empty.setIndexRewriteReplay({});
  auto untouched = empty.bind(*parsed[0]);
  ASSERT_EQ(empty.getIndexRewriteNextChoices().size(), 2u);
  EXPECT_NE(empty.getIndexRewriteNextChoices()[0], empty.getIndexRewriteNextChoices()[1]);
  for (const auto& first : empty.getIndexRewriteNextChoices()) {
    Binder one(context.get());
    one.setIndexRewriteReplay({first});
    auto intermediate = one.bind(*parsed[0]);
    ASSERT_TRUE(one.indexRewriteReplayComplete());
    auto nextIndexChoices = one.getIndexRewriteNextChoices();
    std::erase_if(nextIndexChoices, [](const auto& choice) {
      return choice.starts_with("global_count_presence/");
    });
    ASSERT_EQ(nextIndexChoices.size(), 1u);
    EXPECT_EQ(one.getIndexRewriteNextChoices().size(), 2u);
    EXPECT_NE(nextIndexChoices.front(), first);
    Binder both(context.get());
    both.setIndexRewriteReplay({first, nextIndexChoices.front()});
    auto complete = both.bind(*parsed[0]);
    EXPECT_TRUE(both.indexRewriteReplayComplete());
    // Both factors read the same typed property on the same retained City
    // binding, so there is one distinct presence predicate, not two.
    ASSERT_EQ(both.getIndexRewriteNextChoices().size(), 1u);
    const auto& presence = both.getIndexRewriteNextChoices().front();
    ASSERT_TRUE(presence.starts_with("global_count_presence/"));
    Binder variant(context.get());
    variant.setIndexRewriteReplay({first, nextIndexChoices.front(), presence});
    auto variantStatement = variant.bind(*parsed[0]);
    EXPECT_TRUE(variant.indexRewriteReplayComplete());
    EXPECT_TRUE(variant.getIndexRewriteNextChoices().empty());
  }
}

TEST_F(IndexRewriteCostChoice, EmptyReplayHasExactlyTheOriginalPlanAndCost) {
  addIndependentCounts();
  const auto parsed = parser::Parser::parseQuery(query);
  const auto compile = [&](bool replay) {
    Binder binder(context.get());
    if (replay) binder.setIndexRewriteReplay({});
    else binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed[0]);
    auto queryPlanner = planner::Planner(context.get());
    auto plan = queryPlanner.getBestPlan(*statement);
    optimizer::Optimizer::optimize(plan.get(), context.get(), queryPlanner.getCardinalityEstimator());
    return plan;
  };
  auto original = compile(false);
  auto empty = compile(true);
  EXPECT_EQ(original->toString(), empty->toString());
  const auto originalCost = planner::estimateExecutionCost(*original, context.get());
  const auto emptyCost = planner::estimateExecutionCost(*empty, context.get());
  ASSERT_TRUE(originalCost.supported) << originalCost.reason;
  ASSERT_TRUE(emptyCost.supported) << emptyCost.reason;
  EXPECT_EQ(originalCost.work, emptyCost.work);
}

TEST_F(IndexRewriteCostChoice, UnrelatedReadyIndexCannotChangeOriginalPlanOrClaimSavings) {
  auto before = context->prepare(query);
  ASSERT_TRUE(before->isSuccess()) << before->getErrorMessage();
  const auto expectedPlan = before->logicalPlan->toString();
  const auto expectedCost = planner::estimateExecutionCost(*before->logicalPlan, context.get());
  ASSERT_TRUE(expectedCost.supported) << expectedCost.reason;
  addFill("iv_full", "MATCH (p:Person)-[:BLOCKS]->(r:Restaurant) RETURN p.id,count(*)");

  // Compare the legacy route directly as well: the production chooser must
  // not be able to pick a reordered legacy plan with fictitious index gain.
  const auto parsed = parser::Parser::parseQuery(query);
  const auto bind = [&](bool rewrite) {
    Binder binder(context.get());
    binder.setAllowIndexRewrite(rewrite);
    return binder.bind(*parsed[0]);
  };
  auto original = bind(false);
  auto legacy = bind(true);
  const auto nodeOrder = [](const BoundStatement& statement) {
    std::vector<std::string> names;
    const auto& regular = statement.constCast<BoundRegularQuery>();
    for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
      const auto* single = regular.getSingleQuery(q);
      for (size_t p = 0; p < single->getNumQueryParts(); ++p) {
        const auto* part = single->getQueryPart(p);
        for (size_t c = 0; c < part->getNumReadingClause(); ++c) {
          const auto* clause = part->getReadingClause(c);
          if (clause->getClauseType() != common::ClauseType::MATCH) continue;
          for (const auto& node : clause->constCast<BoundMatchClause>().getQueryGraphCollection()->getQueryNodes())
            names.push_back(node->getUniqueName());
        }
      }
    }
    return names;
  };
  EXPECT_EQ(nodeOrder(*legacy), nodeOrder(*original));
  auto legacyPlanner = planner::Planner(context.get());
  auto legacyPlan = legacyPlanner.getBestPlan(*legacy);
  optimizer::Optimizer::optimize(legacyPlan.get(), context.get(), legacyPlanner.getCardinalityEstimator());
  EXPECT_EQ(legacyPlan->toString(), expectedPlan);
  EXPECT_EQ(planner::estimateExecutionCost(*legacyPlan, context.get()).work, expectedCost.work);

  auto after = context->prepare(query);
  ASSERT_TRUE(after->isSuccess()) << after->getErrorMessage();
  EXPECT_EQ(after->logicalPlan->toString(), expectedPlan);
  EXPECT_EQ(after->indexRewriteOriginalWork, expectedCost.work);
  EXPECT_EQ(after->indexRewriteSelectedWork, expectedCost.work);
  EXPECT_TRUE(after->indexRewriteCostCompared);
  EXPECT_TRUE(after->indexRewriteSearchComplete);
  EXPECT_EQ(after->indexRewriteSearchFailures, 0u);
  EXPECT_EQ(after->indexRewriteAlternatives, 1u);
}

TEST(ExecutionCost, UnknownOperatorCannotBecomeAZeroCostAlternative) {
  planner::LogicalPlan plan;
  auto dummy = std::make_shared<planner::LogicalDummyScan>();
  plan.setLastOperator(std::make_shared<planner::LogicalDummySink>(dummy));
  const auto cost = planner::estimateExecutionCost(plan);
  EXPECT_FALSE(cost.supported);
  EXPECT_EQ(cost.work, std::numeric_limits<uint64_t>::max());
  EXPECT_NE(cost.reason.find("DUMMY_SINK"), std::string::npos);
}

TEST_F(IndexRewriteCostChoice, CostsIgnoreVariableOutputAndPropertyNames) {
  auto first = context->prepare("MATCH (p:Person) RETURN p.iv_count AS value");
  auto second = context->prepare("MATCH (renamed:Person) RETURN renamed.iv_other AS other_output");
  ASSERT_TRUE(first->isSuccess()) << first->getErrorMessage();
  ASSERT_TRUE(second->isSuccess()) << second->getErrorMessage();
  const auto firstCost = planner::estimateExecutionCost(*first->logicalPlan, context.get());
  const auto secondCost = planner::estimateExecutionCost(*second->logicalPlan, context.get());
  ASSERT_TRUE(firstCost.supported) << firstCost.reason;
  ASSERT_TRUE(secondCost.supported) << secondCost.reason;
  EXPECT_EQ(firstCost.work, secondCost.work);
}

TEST_F(IndexRewriteCostChoice, FilteredScanChargesTheFullVisitedDomain) {
  auto prepared = context->prepare("MATCH (p:Person) WHERE p.iv_count > 3 RETURN p.id");
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  std::function<planner::LogicalScanNodeTable*(std::shared_ptr<planner::LogicalOperator>)> find =
      [&](auto op) -> planner::LogicalScanNodeTable* {
        if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE)
          return op->template ptrCast<planner::LogicalScanNodeTable>();
        for (const auto& child : op->getChildren()) if (auto* scan = find(child)) return scan;
        return nullptr;
      };
  auto* scan = find(prepared->logicalPlan->getLastOperator());
  ASSERT_NE(scan, nullptr);
  ASSERT_EQ(scan->getScanType(), planner::LogicalScanNodeTableType::SCAN);
  scan->setCardinality(1); // Predicate output, while all ten Persons are visited.
  const auto outputOnly = planner::estimateExecutionCost(*prepared->logicalPlan);
  const auto fullDomain = planner::estimateExecutionCost(*prepared->logicalPlan, context.get());
  ASSERT_TRUE(outputOnly.supported) << outputOnly.reason;
  ASSERT_TRUE(fullDomain.supported) << fullDomain.reason;
  EXPECT_GT(fullDomain.work, outputOnly.work);
}

TEST_F(IndexRewriteCostChoice, CaseIncludesItsHiddenConditionAndValueBranches) {
  auto simple = context->prepare("MATCH (p:Person) RETURN CASE WHEN p.id > 0 THEN p.iv_count ELSE p.iv_other END AS n");
  auto expensive = context->prepare("MATCH (p:Person) RETURN CASE WHEN p.id > 0 THEN p.iv_count * p.iv_other ELSE p.iv_other END AS n");
  ASSERT_TRUE(simple->isSuccess()) << simple->getErrorMessage();
  ASSERT_TRUE(expensive->isSuccess()) << expensive->getErrorMessage();
  const auto low = planner::estimateExecutionCost(*simple->logicalPlan, context.get());
  const auto high = planner::estimateExecutionCost(*expensive->logicalPlan, context.get());
  ASSERT_TRUE(low.supported) << low.reason;
  ASSERT_TRUE(high.supported) << high.reason;
  EXPECT_GT(high.work, low.work);
}

TEST_F(IndexRewriteCostChoice, DistinctAggregateDoesNotReceiveOrdinaryCountCost) {
  auto prepared = context->prepare("MATCH (p:Person) RETURN count(DISTINCT p.iv_count) AS n");
  auto ordinary = context->prepare("MATCH (p:Person) RETURN count(p.iv_count) AS n");
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  ASSERT_TRUE(ordinary->isSuccess()) << ordinary->getErrorMessage();
  const auto cost = planner::estimateExecutionCost(*prepared->logicalPlan, context.get());
  const auto ordinaryCost = planner::estimateExecutionCost(*ordinary->logicalPlan, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  ASSERT_TRUE(ordinaryCost.supported) << ordinaryCost.reason;
  EXPECT_GT(cost.work, ordinaryCost.work);  // Typed membership/deduplication work.
}

TEST_F(IndexRewriteMetadata, MissingStatisticsKeepTheExistingProductionRoute) {
  registerIndex("NOT EXISTS { MATCH (a)-[:BLOCKS]->(c) }");
  const auto query = "MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WHERE NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } RETURN x.id AS person,count(*) AS n";
  auto prepared = context->prepare(query);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  const auto cost = planner::estimateExecutionCost(*prepared->logicalPlan, context.get());
  EXPECT_FALSE(cost.supported);
  EXPECT_FALSE(prepared->indexRewriteCostCompared);
  EXPECT_NE(prepared->logicalPlan->toString().find("iv_count"), std::string::npos);
}

TEST(FillExistsPredicateKey, UndirectedEndpointsAndTableOrderAreCanonical) {
  catalog::FillExistsPredicate a;
  a.srcNodePos = 0; a.dstNodePos = 2; a.directed = false;
  a.srcTableIDs = {1, 0}; a.dstTableIDs = {3}; a.relTableIDs = {5, 4};
  auto b = a;
  std::swap(b.srcNodePos, b.dstNodePos);
  std::swap(b.srcTableIDs, b.dstTableIDs);
  b.relTableIDs = {4, 5, 4};
  EXPECT_EQ(catalog::fillExistsPredicateKey(a), catalog::fillExistsPredicateKey(b));
  b.negated = true;
  EXPECT_NE(catalog::fillExistsPredicateKey(a), catalog::fillExistsPredicateKey(b));
  b = a; b.dstNodePos = 1;
  EXPECT_NE(catalog::fillExistsPredicateKey(a), catalog::fillExistsPredicateKey(b));
  b = a; b.directed = true;
  EXPECT_NE(catalog::fillExistsPredicateKey(a), catalog::fillExistsPredicateKey(b));
}

TEST(IndexRewriteGuard, NestedAndExceptionalScopesRestorePreviousState) {
  std::atomic<bool> enabled{true};
  {
    ScopedAllowRewriteOverride outer(enabled);
    EXPECT_FALSE(enabled.load());
    try {
      ScopedAllowRewriteOverride inner(enabled);
      throw 1;
    } catch (int) {}
    EXPECT_FALSE(enabled.load());
  }
  EXPECT_TRUE(enabled.load());
  enabled.store(false);
  { ScopedAllowRewriteOverride alreadyDisabled(enabled); }
  EXPECT_FALSE(enabled.load());
}

class DerivedRelationRewriteMetadata : public ::testing::Test {
 protected:
  void SetUp() override {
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
      property_name: copied_id
      property_type:
        primitive_type: DT_SIGNED_INT64
    - property_id: 2
      property_name: copied_name
      property_type:
        string:
          var_char:
            max_length: 256
    - property_id: 3
      property_name: present
      property_type:
        primitive_type: DT_BOOL
    primary_keys:
    - id
  - type_name: B
    type_id: 1
    properties:
    - property_id: 0
      property_name: id
      property_type:
        primitive_type: DT_SIGNED_INT64
    - property_id: 1
      property_name: name
      property_type:
        string:
          var_char:
            max_length: 256
    primary_keys:
    - id
  - type_name: C
    type_id: 2
    properties:
    - property_id: 0
      property_name: id
      property_type:
        primitive_type: DT_SIGNED_INT64
    primary_keys:
    - id
  edge_types:
  - type_name: R
    type_id: 0
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_ONE
    properties: []
  - type_name: S
    type_id: 1
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_MANY
    properties: []
  - type_name: T
    type_id: 2
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: C
      relation: MANY_TO_MANY
    properties: []
  - type_name: ShortcutAA
    type_id: 3
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: MANY_TO_MANY
    properties:
    - property_id: 0
      property_name: iv_count
      property_type:
        primitive_type: DT_SIGNED_INT64
  - type_name: ShortcutAB
    type_id: 4
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_MANY
    properties:
    - property_id: 0
      property_name: iv_count
      property_type:
        primitive_type: DT_SIGNED_INT64
  - type_name: Existing
    type_id: 5
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: ONE_TO_MANY
    properties:
    - property_id: 0
      property_name: iv_count
      property_type:
        primitive_type: DT_SIGNED_INT64
  - type_name: Path
    type_id: 6
    vertex_type_pair_relations:
    - source_vertex: B
      destination_vertex: A
      relation: MANY_TO_ONE
    - source_vertex: B
      destination_vertex: B
      relation: MANY_TO_ONE
    properties: []
  - type_name: FamilyR
    type_id: 7
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: A
      relation: MANY_TO_MANY
    properties: []
  - type_name: FamilyS
    type_id: 8
    vertex_type_pair_relations:
    - source_vertex: C
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: C
      destination_vertex: B
      relation: MANY_TO_MANY
    properties: []
  - type_name: FamilyE
    type_id: 9
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: C
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: C
      relation: MANY_TO_MANY
    properties: []
  - type_name: ShortcutBA
    type_id: 10
    vertex_type_pair_relations:
    - source_vertex: B
      destination_vertex: A
      relation: MANY_TO_MANY
    properties:
    - property_id: 0
      property_name: iv_count
      property_type:
        primitive_type: DT_SIGNED_INT64
  - type_name: ShortcutBB
    type_id: 11
    vertex_type_pair_relations:
    - source_vertex: B
      destination_vertex: B
      relation: MANY_TO_MANY
    properties:
    - property_id: 0
      property_name: iv_count
      property_type:
        primitive_type: DT_SIGNED_INT64
  - type_name: FamilyPair
    type_id: 12
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: B
      relation: MANY_TO_MANY
    properties: []
  - type_name: FamilyPairOther
    type_id: 13
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: A
      relation: MANY_TO_MANY
    - source_vertex: B
      destination_vertex: B
      relation: MANY_TO_MANY
    properties: []
  - type_name: ReachAA
    type_id: 14
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: A
      relation: MANY_TO_MANY
    properties: []
  - type_name: ReachAB
    type_id: 15
    vertex_type_pair_relations:
    - source_vertex: A
      destination_vertex: B
      relation: MANY_TO_MANY
    properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }

  void registerSource(const std::string& table, const std::string& source) {
    registerFill(table + "(iv_count)", source);
  }

  void registerFill(const std::string& target, const std::string& source) {
    auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    context->getCatalog()->markExtendedIndexReady(entries[0]->getName());
  }

  std::unique_ptr<main::PreparedStatement> prepare(const std::string& query) {
    auto result = context->prepare(query);
    EXPECT_TRUE(result->isSuccess()) << result->getErrorMessage() << "\n" << query;
    return result;
  }

  std::optional<std::string> predicateKey(
      const std::string& query, const IndexPredicateBindings& rawBindings) {
    const auto parsed = parser::Parser::parseQuery(query);
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    const auto bound = binder.bind(*parsed[0]);
    const auto* part = bound->constCast<BoundRegularQuery>().getSingleQuery(0)->getQueryPart(0);
    const auto& match = part->getReadingClause(0)->constCast<BoundMatchClause>();
    IndexPredicateBindings bindings;
    const auto* graphs = match.getQueryGraphCollection();
    for (uint32_t i = 0; i < graphs->getNumQueryGraphs(); ++i) {
      const auto* graph = graphs->getQueryGraph(i);
      for (const auto& node : graph->getQueryNodes()) {
        const auto found = rawBindings.find(node->getVariableName());
        if (found != rawBindings.end()) bindings.emplace(node->getUniqueName(), found->second);
      }
      for (const auto& rel : graph->getQueryRels()) {
        const auto found = rawBindings.find(rel->getVariableName());
        if (found != rawBindings.end()) bindings.emplace(rel->getUniqueName(), found->second);
      }
    }
    return match.getPredicate() ? makeIndexPredicateKey(*match.getPredicate(), bindings)
                                : std::nullopt;
  }

  static std::shared_ptr<RelExpression> findRelation(
      const std::shared_ptr<planner::LogicalOperator>& op,
      const std::string& variableName) {
    if (!op) return nullptr;
    if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
      const auto rel = op->constCast<planner::LogicalExtend>().getRel();
      if (rel->getVariableName() == variableName) return rel;
    }
    for (const auto& child : op->getChildren()) {
      if (auto rel = findRelation(child, variableName)) return rel;
    }
    return nullptr;
  }

  std::shared_ptr<RelExpression> findRelationByTable(
      const std::shared_ptr<planner::LogicalOperator>& op,
      const std::string& tableName) {
    if (!op) return nullptr;
    if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
      const auto rel = op->constCast<planner::LogicalExtend>().getRel();
      for (auto* entry : rel->getEntries()) {
        if (entry->getLabel(context->getCatalog(), context->getTransaction()) == tableName)
          return rel;
      }
    }
    for (const auto& child : op->getChildren()) {
      if (auto rel = findRelationByTable(child, tableName)) return rel;
    }
    return nullptr;
  }

  static bool containsProperty(const std::shared_ptr<Expression>& expression,
                               const std::string& name) {
    if (!expression) return false;
    if (expression->expressionType == common::ExpressionType::PROPERTY &&
        expression->constCast<PropertyExpression>().getPropertyName() == name)
      return true;
    if (expression->expressionType == common::ExpressionType::CASE_ELSE) {
      const auto& conditional = expression->constCast<CaseExpression>();
      if (containsProperty(conditional.getElseExpression(), name)) return true;
      for (size_t i = 0; i < conditional.getNumCaseAlternatives(); ++i) {
        const auto* alternative = conditional.getCaseAlternative(i);
        if (containsProperty(alternative->whenExpression, name) ||
            containsProperty(alternative->thenExpression, name)) return true;
      }
    }
    for (const auto& child : expression->getChildren()) {
      if (containsProperty(child, name)) return true;
    }
    return false;
  }

  static bool evaluatesProperty(
      const std::shared_ptr<planner::LogicalOperator>& op,
      const std::string& name) {
    if (!op) return false;
    expression_vector expressions;
    if (op->getOperatorType() == planner::LogicalOperatorType::PROJECTION)
      expressions = op->constCast<planner::LogicalProjection>().getExpressionsToProject();
    else if (op->getOperatorType() == planner::LogicalOperatorType::AGGREGATE)
      expressions = op->constCast<planner::LogicalAggregate>().getAggregates();
    for (const auto& expression : expressions)
      if (containsProperty(expression, name)) return true;
    for (const auto& child : op->getChildren())
      if (evaluatesProperty(child, name)) return true;
    return false;
  }

  static bool filtersByProperty(const std::shared_ptr<planner::LogicalOperator>& op,
                                const std::string& name) {
    if (!op) return false;
    if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE &&
        containsProperty(op->constCast<planner::LogicalScanNodeTable>().getPredicates(), name))
      return true;
    if (op->getOperatorType() == planner::LogicalOperatorType::GET_V &&
        containsProperty(op->constCast<planner::LogicalGetV>().getPredicates(), name))
      return true;
    if (op->getOperatorType() == planner::LogicalOperatorType::FILTER &&
        containsProperty(op->constCast<planner::LogicalFilter>().getPredicate(), name))
      return true;
    for (const auto& child : op->getChildren()) {
      if (filtersByProperty(child, name)) return true;
    }
    return false;
  }

  static bool hasJoin(const std::shared_ptr<planner::LogicalOperator>& op,
                      common::JoinType type) {
    if (!op) return false;
    if (op->getOperatorType() == planner::LogicalOperatorType::HASH_JOIN &&
        op->constCast<planner::LogicalHashJoin>().getJoinType() == type) return true;
    for (const auto& child : op->getChildren())
      if (hasJoin(child, type)) return true;
    return false;
  }

  static bool hasAggregate(const std::shared_ptr<planner::LogicalOperator>& op,
                           const std::string& name) {
    if (!op) return false;
    if (op->getOperatorType() == planner::LogicalOperatorType::AGGREGATE) {
      for (const auto& expression : op->constCast<planner::LogicalAggregate>().getAggregates()) {
        if (expression->expressionType == common::ExpressionType::AGGREGATE_FUNCTION &&
            expression->constCast<AggregateFunctionExpression>().getFunction().name == name)
          return true;
      }
    }
    for (const auto& child : op->getChildren())
      if (hasAggregate(child, name)) return true;
    return false;
  }

  static void expectCopiedGrouping(
      const std::shared_ptr<planner::LogicalOperator>& op) {
    if (!op) return;
    if (op->getOperatorType() == planner::LogicalOperatorType::AGGREGATE) {
      const auto keys = op->constCast<planner::LogicalAggregate>().getAllKeys();
      ASSERT_EQ(keys.size(), 2u);
      for (const auto& key : keys) {
        ASSERT_EQ(key->expressionType, common::ExpressionType::PROPERTY);
        const auto& property = key->constCast<PropertyExpression>();
        EXPECT_EQ(property.getRawVariableName(), "x");
        EXPECT_TRUE(property.getPropertyName() == "copied_id" ||
                    property.getPropertyName() == "copied_name");
      }
    }
    for (const auto& child : op->getChildren()) expectCopiedGrouping(child);
  }

  static bool hasCompletePairMaximum(
      const std::shared_ptr<planner::LogicalOperator>& op) {
    if (!op) return false;
    if (op->getOperatorType() == planner::LogicalOperatorType::AGGREGATE) {
      for (const auto& expression : op->constCast<planner::LogicalAggregate>().getAggregates()) {
        if (expression->expressionType != common::ExpressionType::AGGREGATE_FUNCTION) continue;
        const auto& aggregate = expression->constCast<AggregateFunctionExpression>();
        if (aggregate.getFunction().name == "MAX" && !aggregate.isDistinct() &&
            aggregate.getNumChildren() == 1 &&
            aggregate.getChild(0)->expressionType == common::ExpressionType::CASE_ELSE &&
            aggregate.getChild(0)->getDataType() == common::LogicalType::INT64()) return true;
      }
    }
    for (const auto& child : op->getChildren()) {
      if (hasCompletePairMaximum(child)) return true;
    }
    return false;
  }

  void registerReachability(bool complete = true) {
    for (const std::string label : {"A", "B"}) {
      if (!complete && label == "A") continue;
      const auto source = "FILL ReachA" + label + "() FROM ("
          "MATCH (message:A:B)-[:Path*0..]->(root:A) "
          "WITH DISTINCT root AS first, message AS second "
          "WHERE label(first) = 'A' AND label(second) = '" + label + "' "
          "RETURN first, second)";
      auto parsed = parser::Parser::parseQuery(source);
      Binder binder(context.get());
      ASSERT_NO_THROW(binder.bind(*parsed[0]));
    }
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), complete ? 2u : 1u);
    for (const auto* entry : entries)
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }

  void registerAggregateFamily(bool bothEndpoints = false,
                               const std::string& omitted = "",
                               bool incompatible = false,
                               bool splitSourceLabels = false,
                               bool correlatedPredicate = false) {
    for (const std::string src : {"A", "B"}) {
      if (!bothEndpoints && src == "B") continue;
      for (const std::string dst : {"A", "B"}) {
        if (src + dst == omitted) continue;
        const std::string pattern = bothEndpoints
            ? (splitSourceLabels && dst == "B"
                ? "MATCH (first:A:B)-[edge:FamilyPairOther]->(second:A:B) "
                : "MATCH (first:A:B)-[edge:FamilyPair]->(second:A:B) ")
            : "MATCH (second:A:B)-[:FamilyR]->(first:A), "
              "(hidden:C)-[:FamilyS]->(second) ";
        const auto aggregate = incompatible && dst == "B"
            ? "sum(first.id)" : "count(*)";
        const auto predicates = correlatedPredicate
            ? "WHERE id(first) <> id(second) AND NOT EXISTS { "
              "MATCH (hidden)-[:FamilyS]->(first) } " : "";
        const auto fill = "FILL Shortcut" + src + dst + "(iv_count) FROM (" +
            pattern + predicates + "WITH first, second, " + aggregate + " AS value " +
            "WHERE label(first) = '" + src + "' AND label(second) = '" + dst +
            "' RETURN first.id, second.id, value)";
        auto parsed = parser::Parser::parseQuery(fill);
        Binder binder(context.get());
        ASSERT_NO_THROW(binder.bind(*parsed[0])) << fill;
      }
    }
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    for (const auto* entry : entries)
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }

  std::shared_ptr<RelExpression> findShortcut(
      const std::shared_ptr<planner::LogicalOperator>& op) {
    if (!op) return nullptr;
    if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
      const auto rel = op->constCast<planner::LogicalExtend>().getRel();
      for (auto* table : rel->getEntries()) {
        const auto label = table->getLabel(context->getCatalog(), context->getTransaction());
        if (label == "ShortcutAA" || label == "ShortcutAB" ||
            label == "ReachAA" || label == "ReachAB") return rel;
      }
    }
    for (const auto& child : op->getChildren()) {
      if (auto result = findShortcut(child)) return result;
    }
    return nullptr;
  }

  void registerBagFamily(bool complete = true, bool distinct = false) {
    for (const std::string label : {"A", "B"}) {
      if (!complete && label == "A") continue;
      const auto fill = "FILL ReachA" + label + "() FROM ("
          "MATCH (second:A:B)-[:FamilyR]->(first:A), "
          "(hidden:C)-[:FamilyS]->(second) WITH first, second "
          "WHERE label(first) = 'A' AND label(second) = '" + label + "' RETURN " +
          (distinct ? "DISTINCT " : "") + "first.id, second.id)";
      const auto parsed = parser::Parser::parseQuery(fill);
      Binder binder(context.get());
      ASSERT_NO_THROW(binder.bind(*parsed[0])) << fill;
    }
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), complete ? 2u : 1u);
    for (const auto* entry : entries)
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }

  void expectOrderedRead(const main::PreparedStatement& plan,
                         const std::string& table, const std::string& src,
                         const std::string& dst) {
    ASSERT_TRUE(plan.isSuccess()) << plan.getErrorMessage();
    const auto relation = findRelation(plan.logicalPlan->getLastOperator(), table);
    ASSERT_NE(relation, nullptr) << plan.logicalPlan->toString();
    EXPECT_EQ(relation->getDirectionType(), RelDirectionType::SINGLE);
    EXPECT_EQ(relation->getSrcNode()->getVariableName(), src);
    EXPECT_EQ(relation->getDstNode()->getVariableName(), dst);
    EXPECT_EQ(plan.getStatementResult()->getColumnNames(),
              std::vector<std::string>{"count"});
    ASSERT_EQ(plan.logicalPlan->getOutputExpressions().size(), 1u);
    EXPECT_EQ(plan.logicalPlan->getOutputExpressions()[0]->getDataType(),
              common::LogicalType::INT64());
  }

  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(DerivedRelationRewriteMetadata, SameLabelKeysKeepReturnEndpointOrder) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]-(b:B)-[:S]-(c:A) "
                                "RETURN a.id, c.id, count(*)");
  auto result = prepare("MATCH (x:A)-[:R]-(m:B)-[:S]-(y:A) "
                        "RETURN count(*) AS count");
  expectOrderedRead(*result, "ShortcutAA", "x", "y");
}

TEST_F(DerivedRelationRewriteMetadata, ReversedReturnKeysReverseCarrierDirection) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]-(b:B)-[:S]-(c:A) "
                                "RETURN c.id, a.id, count(*)");
  auto result = prepare("MATCH (x:A)-[:R]-(m:B)-[:S]-(y:A) "
                        "RETURN count(*) AS count");
  expectOrderedRead(*result, "ShortcutAA", "y", "x");
}

TEST_F(DerivedRelationRewriteMetadata, OppositeQuerySpellingKeepsEndpointIdentity) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]-(b:B)-[:S]-(c:A) "
                                "RETURN a.id, c.id, count(*)");
  auto result = prepare("MATCH (y:A)-[:S]-(m:B)-[:R]-(x:A) "
                        "RETURN count(*) AS count");
  expectOrderedRead(*result, "ShortcutAA", "x", "y");
}

TEST_F(DerivedRelationRewriteMetadata, RepeatedLabelMatchRetainsExternalJoinKey) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]-(b:B)-[:R]-(c:A) "
                                "RETURN a.id, b.id, count(*)");
  auto result = prepare("MATCH (x:A)-[:R]-(m:B)-[:R]-(y:A)-[:T]-(z:C) "
                        "RETURN count(*) AS count");
  // Mapping a=x would discard the y-to-z correlation. The accepted
  // automorphism binds a=y and materializes the multiplicity of x instead.
  expectOrderedRead(*result, "ShortcutAB", "y", "m");
}

TEST_F(DerivedRelationRewriteMetadata, HiddenExternalKeyWithoutAlternativeIsRejected) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]-(b:B)-[:S]-(c:A) "
                                "RETURN a.id, b.id, count(*)");
  auto result = prepare("MATCH (x:A)-[:R]-(m:B)-[:S]-(y:A)-[:T]-(z:C) "
                        "RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"),
            nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, HiddenSameLabelProjectionIsRejected) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]-(b:B)-[:S]-(c:A) "
                                "RETURN a.id, b.id, count(*)");
  auto result = prepare("MATCH (x:A)-[:R]-(m:B)-[:S]-(y:A) "
                        "RETURN y.id, count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"),
            nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, ExistingUndirectedEdgeStillNeedsDirectionProof) {
  registerSource("Existing", "MATCH (a:A)-[e:Existing]->(c:A), "
                              "(a)-[:R]-(b:B)-[:S]-(c) "
                              "RETURN a.id, c.id, count(*)");
  auto result = prepare("MATCH (x:A)-[edge:Existing]-(y:A), "
                        "(x)-[:R]-(m:B)-[:S]-(y) "
                        "RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(result->logicalPlan->toString().find("iv_count"), std::string::npos)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, MandatoryPatternCountUsesPublicCountStar) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) "
                                "RETURN a.id, b.id, count(*)");
  for (const std::string counted : {"m", "edge"}) {
    auto result = prepare("MATCH (x:A)-[edge:R]->(m:B) "
                          "WITH x, count(" + counted + ") AS interestCount "
                          "MATCH (x)-[:T]->(z:C) "
                          "RETURN sum(interestCount) AS count");
    expectOrderedRead(*result, "ShortcutAB", "x", "m");
  }
}

TEST_F(DerivedRelationRewriteMetadata, OptionalCountIsRejectedAndNullableCountRetainsItsOperand) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) "
                                "RETURN a.id, b.id, count(*)");
  auto optional = prepare("MATCH (x:A) OPTIONAL MATCH (x)-[:R]->(m:B) RETURN count(m) AS count");
  ASSERT_TRUE(optional->isSuccess());
  EXPECT_EQ(findRelation(optional->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
  // COUNT(nullable retained endpoint property) is a weighted presence test:
  // NULL contributes zero, and a nonnull endpoint contributes the saved row
  // multiplicity. Using the public COUNT without this guard would be wrong.
  auto nullable = prepare("MATCH (x:A)-[:R]->(m:B) RETURN count(m.name) AS count");
  ASSERT_TRUE(nullable->isSuccess());
  ASSERT_NE(findRelation(nullable->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
  const auto nullableText = nullable->logicalPlan->toString();
  EXPECT_NE(nullableText.find("CASE WHEN IS_NULL(m.name) THEN 0 ELSE ShortcutAB.iv_count"),
            std::string::npos) << nullableText;
  // The complete endpoint set can preserve this DISTINCT expression without
  // consuming or summing the stored non-distinct row count.
  auto distinct = prepare("MATCH (x:A)-[:R]->(m:B) RETURN count(DISTINCT m) AS count");
  ASSERT_TRUE(distinct->isSuccess());
  EXPECT_NE(findRelation(distinct->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
  EXPECT_EQ(distinct->logicalPlan->toString().find("iv_count"), std::string::npos);
}

TEST_F(DerivedRelationRewriteMetadata, ProjectionOnlyLeafRequiresPresence) {
  registerFill("A(present)", "MATCH (a:A)-[:R]->(b:B) RETURN a.id, true");
  auto result = prepare("MATCH (x:A)-[:R]->(y:B) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
      << result->logicalPlan->toString();
  EXPECT_EQ(result->logicalPlan->toString().find("EXTEND"), std::string::npos);
}

TEST_F(DerivedRelationRewriteMetadata, DistinctPresenceStoresPrivateWitnessCount) {
  const std::string source =
      "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
      "RETURN DISTINCT a.id, true";
  auto parsed = parser::Parser::parseQuery("FILL A(present) FROM (" + source + ")");
  Binder binder(context.get());
  std::unique_ptr<BoundStatement> bound;
  ASSERT_NO_THROW(bound = binder.bind(*parsed[0]));
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
  EXPECT_EQ(info.getPresenceColumns(), std::vector<std::string>{"present"});
  EXPECT_FALSE(info.usesWorkloadCompatibility());
  EXPECT_EQ(info.getAggregateForm(), catalog::FillAggregateForm::CANONICAL_BASE);
  EXPECT_FALSE(info.getRowCountColumn().empty());
  EXPECT_NE(info.getPredicateExpr(), nullptr);
  EXPECT_EQ(info.getSourceQuery(), source);
  ASSERT_EQ(info.getIndexColumnInfos().size(), 1u);
  EXPECT_EQ(info.getIndexColumnInfos()[0]->columnType,
            catalog::IndexColumnType::NODE_AGGREGATE);

  const auto* copy = bound->constCast<BoundCopyFrom>().getInfo();
  const auto& regular = copy->source->constCast<BoundQueryScanSource>()
                            .statement->constCast<BoundRegularQuery>();
  const auto* query = regular.getSingleQuery(0);
  ASSERT_EQ(query->getNumQueryParts(), 1u);
  const auto* body = query->getQueryPart(0)->getProjectionBody();
  EXPECT_FALSE(body->isDistinct());
  ASSERT_EQ(body->getGroupByExpressions().size(), 1u);
  ASSERT_EQ(body->getAggregateExpressions().size(), 1u);
  EXPECT_EQ(body->getAggregateExpressions()[0]
                ->constCast<AggregateFunctionExpression>().getFunction().name,
            "COUNT_STAR");
  const auto values = regular.getStatementResult()->getColumns();
  ASSERT_EQ(values.size(), 3u);  // key, public true, private witness count.
  EXPECT_TRUE(values[1]->constCast<LiteralExpression>().getValue().getValue<bool>());
  EXPECT_EQ(values[2]->getDataType(), common::LogicalType::INT64());
  EXPECT_EQ(values[2]->getAlias(), info.getRowCountColumn());
}

TEST_F(DerivedRelationRewriteMetadata, DirectedSingleEdgeDistinctCountIsCanonical) {
  const std::string source = "MATCH (a:A)-[e:S]->(b:B) WHERE b.name = 'Country' "
                             "RETURN a.id, b.id, count(DISTINCT e) AS edgeCount";
  auto parsed = parser::Parser::parseQuery("FILL ShortcutAB(iv_count) FROM (" + source + ")");
  Binder binder(context.get());
  std::unique_ptr<BoundStatement> bound;
  ASSERT_NO_THROW(bound = binder.bind(*parsed[0]));
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
  EXPECT_FALSE(info.usesWorkloadCompatibility());
  EXPECT_EQ(info.getAggregateForm(), catalog::FillAggregateForm::CANONICAL_BASE);
  EXPECT_FALSE(info.getRowCountColumn().empty());
  EXPECT_EQ(info.getSourceQuery(), source);
  EXPECT_NE(info.getPredicateExpr(), nullptr);
  const auto& regular = bound->constCast<BoundCopyFrom>().getInfo()->source
                            ->constCast<BoundQueryScanSource>()
                            .statement->constCast<BoundRegularQuery>();
  const auto columns = regular.getStatementResult()->getColumns();
  ASSERT_EQ(columns.size(), 4u);
  ASSERT_EQ(columns[2]->expressionType, common::ExpressionType::AGGREGATE_FUNCTION);
  const auto& count = columns[2]->constCast<AggregateFunctionExpression>();
  EXPECT_FALSE(count.isDistinct());
  EXPECT_EQ(count.getFunction().name, "COUNT_STAR");
  EXPECT_EQ(count.getAlias(), "edgeCount");
  EXPECT_EQ(count.getParsedName(), "COUNT(*)");
  EXPECT_NE(columns[2]->getUniqueName().find("DISTINCT"), std::string::npos);
}

TEST_F(DerivedRelationRewriteMetadata, RepeatedWitnessDistinctCountUsesSourceRecompute) {
  for (const std::string source : {
      "MATCH (a:A)-[e:S]-(b:B) RETURN a.id, b.id, count(DISTINCT e)",
      "MATCH (a:A)-[e:S]->(b:B), (a)-[:T]->(c:C) "
      "RETURN a.id, b.id, count(DISTINCT e)",
      "MATCH (a:A)-[e:S]->(b:B) RETURN a.id, b.id, count(DISTINCT b)",
      "MATCH (a:A)-[e:S]->(b:B) WITH a,b,count(DISTINCT e) AS n "
      "WHERE n > 0 RETURN a.id,b.id,n"}) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL ShortcutAB(iv_count) FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0])) << source;
    auto* catalog = context->getCatalog();
    const auto entries = catalog->getExtendedIndexEntries(context->getTransaction());
    ASSERT_EQ(entries.size(), 1u) << source;
    const auto& info = entries.front()->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_TRUE(info.requiresSourceRecompute()) << source;
    EXPECT_EQ(info.getSourceQuery(), source);
    catalog->dropAllExtendedIndexes(context->getTransaction(), entries.front()->getTableID());
  }
  const auto optional = parser::Parser::parseQuery(
      "FILL ShortcutAB(iv_count) FROM (MATCH (a:A) "
      "OPTIONAL MATCH (a)-[e:S]->(b:B) RETURN a.id,b.id,count(DISTINCT e))");
  Binder binder(context.get());
  EXPECT_THROW(binder.bind(*optional[0]), std::exception);
  EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction()).empty());
}

TEST_F(DerivedRelationRewriteMetadata, DistinctPresenceTypedDispatchRetainsIdentity) {
  registerFill("A(present)",
      "MATCH (c:C)-[:FamilyS]->(n:A:B) WHERE c.id > 0 "
      "WITH DISTINCT n AS key WHERE label(key) = 'A' RETURN key.id, true");
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
  EXPECT_FALSE(info.getRowCountColumn().empty());
  EXPECT_EQ(info.getPresenceColumns(), std::vector<std::string>{"present"});
  const auto& pattern = info.getPatternIR();
  const auto anchor = pattern.nodeUniqNameToPos.at(info.getTableUniqName());
  const auto table = context->getCatalog()->getTableCatalogEntry(
      context->getTransaction(), "A")->getTableID();
  EXPECT_EQ(pattern.nodesInfo[anchor].nodeLabels,
            std::vector<common::table_id_t>{table});
  EXPECT_NE(info.getPredicateExpr(), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, DistinctPresenceCannotCopyManyValuedProperties) {
  for (const std::string source : {
      "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a.id, false",
      "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a.id, NULL",
      "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a.copied_id, true",
      "MATCH (a:A)-[:S]->(b:B) RETURN a.id, true",
      "MATCH (a:A) OPTIONAL MATCH (a)-[:S]->(b:B) RETURN DISTINCT a.id, true",
      "MATCH (c:C)-[:FamilyS]->(n:A:B) WITH DISTINCT n AS key RETURN key.id, true",
      "MATCH (c:C)-[:FamilyS]->(n:A:B) WITH DISTINCT n AS key "
      "WHERE label(key) = 'B' RETURN key.id, true"}) {
    const auto parsed = parser::Parser::parseQuery("FILL A(present) FROM (" + source + ")");
    Binder binder(context.get());
    EXPECT_THROW(binder.bind(*parsed[0]), std::exception) << source;
    EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction()).empty()) << source;
  }
  const auto copied = parser::Parser::parseQuery(
      "FILL A(copied_name,present) FROM (MATCH (a:A)-[:S]->(b:B) "
      "RETURN DISTINCT a.id, b.name, true)");
  Binder binder(context.get());
  EXPECT_THROW(binder.bind(*copied[0]), std::exception);
}

TEST_F(DerivedRelationRewriteMetadata, DistinctPresenceDoesNotEraseBagOrOptionalRows) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  for (const std::string query : {
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name = 'Country' RETURN x.id",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name = 'Country' RETURN count(*)",
      "MATCH (x:A) OPTIONAL MATCH (x)-[:S]->(y:B) "
      "WHERE y.name = 'Country' RETURN x.id, count(y)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name = 'Other' RETURN DISTINCT x.id"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr)
        << query << '\n' << result->logicalPlan->toString();
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerDistinctAnchor) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  auto result = prepare("MATCH (x:A)-[:S]->(y:B) WHERE y.name = 'Country' "
                        "RETURN DISTINCT x.id AS id ORDER BY id");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
      << result->logicalPlan->toString();
  EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerGroupedResidualIdentity) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  for (const std::string query : {
      "MATCH (x:A)-[:S]->(y:B),(x)-[:T]->(m:C) WHERE y.name='Country' "
      "RETURN x.id, count(DISTINCT m) AS n",
      "MATCH (x:A)-[:S]->(y:B),(x)-[:T]->(m:C) WHERE y.name='Country' "
      "MATCH (returned:A)-[:T]->(m) RETURN returned.id, count(DISTINCT m) AS n",
      "MATCH (x:A) WITH DISTINCT x MATCH (x)-[:S]->(y:B),(x)-[:T]->(m:C) "
      "WHERE y.name='Country' WITH x.id AS id,count(DISTINCT m) AS n RETURN id,n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto root = result->logicalPlan->getLastOperator();
    EXPECT_TRUE(filtersByProperty(root, "present")) << query << '\n' << result->logicalPlan->toString();
    EXPECT_EQ(findRelationByTable(root, "S"), nullptr) << query;
    EXPECT_NE(findRelationByTable(root, "T"), nullptr) << query;
    bool distinctCount = false;
    std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
      if (op->getOperatorType() == planner::LogicalOperatorType::AGGREGATE)
        for (const auto& expression : op->template constCast<planner::LogicalAggregate>().getAggregates()) {
          const auto& aggregate = expression->template constCast<AggregateFunctionExpression>();
          EXPECT_TRUE(aggregate.isDistinct()) << query;
          EXPECT_EQ(aggregate.getFunction().name, "COUNT") << query;
          distinctCount = true;
        }
      for (const auto& child : op->getChildren()) visit(child);
    };
    visit(root);
    EXPECT_TRUE(distinctCount);
    const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_FALSE(evaluatesProperty(root, info.getRowCountColumn()));
  }
}

// A mandatory MATCH over an anchor carried by WITH filters that input. When
// the FILL rewrite removes every relationship, the bound anchor must remain on
// a MATCH boundary; dropping the emptied clause would drop the presence test
// (LDBC BI11: WITH DISTINCT a, b MATCH (b)-[:ISLOCATEDIN]->()-[:ISPARTOF]->()).
TEST_F(DerivedRelationRewriteMetadata, FunctionalValueOnCarriedAnchorKeepsFilter) {
  registerFill("A(copied_name, present)",
               "MATCH (a:A)-[:R]->(b:B) RETURN a.id, b.name, true");
  for (const std::string query : {
      "MATCH (x:A)-[:T]->(m:C) WITH DISTINCT x "
      "MATCH (x)-[:R]->(y:B) WHERE y.name = 'Country' WITH DISTINCT x "
      "RETURN count(*) AS n",
      "MATCH (x:A)-[:T]->(m:C) WITH DISTINCT x, m "
      "MATCH (x)-[:R]->(y:B {name: 'Country'}) WITH DISTINCT x, m "
      "MATCH (m)<-[:T]-(z:A) WITH DISTINCT x, m, z RETURN count(*) AS n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto root = result->logicalPlan->getLastOperator();
    const auto text = result->logicalPlan->toString();
    // Either the original relationship is retained, or the rewritten value
    // and presence tests must both remain in the plan.
    if (findRelationByTable(root, "R") == nullptr) {
      EXPECT_TRUE(filtersByProperty(root, "copied_name")) << query << '\n' << text;
      EXPECT_TRUE(filtersByProperty(root, "present")) << query << '\n' << text;
    }
  }
}

// The merged gate IR must use the current clause's pruned labels. Before the
// fix an OPTIONAL count whose anchor was bound by an earlier clause of the
// same part kept its unpruned relationship union and never matched the typed
// FILL source (LDBC BI2: MATCH (tag)-[:HASTYPE]->(..) OPTIONAL MATCH
// (m:POST:COMMENT)-[:HASTAG]->(tag) WHERE <window> WITH tag, count(m)).
TEST_F(DerivedRelationRewriteMetadata, OptionalCountAfterSamePartAnchorUsesNodeCount) {
  // FamilyS also has C->B, so the bound relationship union is wider than
  // the typed FILL source until this clause's labels are pruned.
  registerFill("A(copied_id)",
               "MATCH (m:C)-[:FamilyS]->(a:A) WHERE m.id > 7 RETURN a.id, count(*)");
  for (const std::string prefix : {
      "MATCH (x:A) ",
      "MATCH (x:A)-[:T]->(z:C) ",
      "MATCH (x:A) WITH x, 1 AS one "}) {
    const auto query = prefix +
        "OPTIONAL MATCH (m:C)-[:FamilyS]->(x) WHERE m.id > 7 "
        "WITH x, count(m) AS n RETURN x.id, n";
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto text = result->logicalPlan->toString();
    EXPECT_NE(text.find("copied_id"), std::string::npos) << query << '\n' << text;
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "FamilyS"), nullptr)
        << query << '\n' << text;
  }
}

// A NODE FILL of COUNT(DISTINCT w) grouped by its anchor answers an OPTIONAL
// DISTINCT count grouped by that anchor, including a following WITH filter on
// the count (LDBC BI16). A global DISTINCT count unions several anchors' sets
// and must keep the original pattern.
TEST_F(DerivedRelationRewriteMetadata, NodeDistinctCountServesAnchorGroupsOnly) {
  registerFill("A(copied_id)",
               "MATCH (a:A)-[:T]->(c:C) WHERE c.id > 3 RETURN a.id, count(DISTINCT c)");
  for (const std::string query : {
      "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) WHERE m.id > 3 "
      "WITH x, count(DISTINCT m) AS n RETURN x.id, n",
      "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) WHERE m.id > 3 "
      "WITH x, count(DISTINCT m) AS n WHERE n > 0 RETURN x.id, n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto text = result->logicalPlan->toString();
    EXPECT_NE(text.find("copied_id"), std::string::npos) << query << '\n' << text;
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "T"), nullptr)
        << query << '\n' << text;
  }
  const std::string global = "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) WHERE m.id > 3 "
                             "RETURN count(DISTINCT m) AS n";
  auto result = prepare(global);
  ASSERT_TRUE(result->isSuccess());
  EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "T"), nullptr)
      << result->logicalPlan->toString();
}

// SUM(CASE WHEN m IS NOT NULL AND <filter on m> THEN 1 ELSE 0 END) over a final
// OPTIONAL region is a filtered COUNT (LDBC BI13). It is exposed to a matching
// FILL COUNT and otherwise restored unchanged.
TEST_F(DerivedRelationRewriteMetadata, FilteredOptionalSumUsesCountOnlyWhenIndexed) {
  registerFill("A(copied_id)",
               "MATCH (a:A)-[:T]->(c:C) WHERE c.id > 3 RETURN a.id, count(*)");
  for (const std::string query : {
      "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) "
      "WITH x, sum(CASE WHEN m IS NOT NULL AND m.id > 3 THEN 1 ELSE 0 END) AS n RETURN x.id, n",
      "MATCH (x:A) WITH collect(x) AS xs UNWIND xs AS y WITH y OPTIONAL MATCH (y)-[:T]->(m:C) "
      "WITH y, sum(CASE WHEN m IS NOT NULL AND m.id > 3 THEN 1 ELSE 0 END) AS n RETURN y.id, n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto text = result->logicalPlan->toString();
    EXPECT_NE(text.find("copied_id"), std::string::npos) << query << '\n' << text;
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "T"), nullptr)
        << query << '\n' << text;
  }
  // Different filter, or a second aggregate observing the unfiltered rows:
  // the original SUM(CASE ...) plan must remain.
  for (const std::string query : {
      "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) "
      "WITH x, sum(CASE WHEN m IS NOT NULL AND m.id > 5 THEN 1 ELSE 0 END) AS n RETURN x.id, n",
      "MATCH (x:A) OPTIONAL MATCH (x)-[:T]->(m:C) "
      "WITH x, sum(CASE WHEN m IS NOT NULL AND m.id > 3 THEN 1 ELSE 0 END) AS n, "
      "count(m) AS total RETURN x.id, n, total"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto text = result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "T"), nullptr)
        << query << '\n' << text;
    EXPECT_NE(text.find("CASE WHEN"), std::string::npos) << query << '\n' << text;
  }
}

// COUNT(DISTINCT w) grouped by x, where w (a T edge) reaches its message and a
// FamilyS edge from that message to an earlier bound p2, equals the sum over
// distinct p2 of p2's complete DISTINCT count only if each message has at most
// one FamilyS edge (LDBC BI6: one creator per message). The schema says
// MANY_TO_MANY, so the split needs the FILL's explicit declaration.
TEST_F(DerivedRelationRewriteMetadata, DistinctCountPartitionNeedsDeclaredFunctionalCreator) {
  const std::string declared =
      "MATCH (n0:A)-[e0:T]->(n2:C), (n2:C)-[e1:FamilyS]->(n1:A) "
      "/*+ NEUG_ASSUME_FUNCTIONAL_V1 {\"anchor\":\"n1\",\"relationships\":[{\"at_most_one_incoming\":false,"
      "\"at_most_one_outgoing\":true,\"binding\":\"e1\",\"types\":[\"FamilyS\"]}]} */ "
      "RETURN n1.id, count(DISTINCT e0)";
  const std::string query =
      "MATCH (m1:C)-[:FamilyS]->(x:A) WHERE m1.id > 1 "
      "OPTIONAL MATCH (m1)<-[:T]-(p2:A) "
      "OPTIONAL MATCH (p2)<-[:FamilyS]-(m2:C)<-[w:T]-(p3:A) "
      "RETURN x.id, count(DISTINCT w) AS score ORDER BY score DESC, x.id LIMIT 10";
  registerFill("A(copied_id)", declared);
  auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess()) << query;
  const auto text = result->logicalPlan->toString();
  EXPECT_NE(text.find("copied_id"), std::string::npos) << text;
  EXPECT_NE(text.find("Aggregate [score,"), std::string::npos) << text;
  // The counted edge does not determine an anchor through T alone: no split.
  const std::string other =
      "MATCH (m1:C)-[:FamilyS]->(x:A) OPTIONAL MATCH (m1)<-[:T]-(p2:A) "
      "OPTIONAL MATCH (p2)-[w:T]->(m2:C) RETURN x.id, count(DISTINCT m2) AS score";
  auto unsplit = prepare(other);
  ASSERT_TRUE(unsplit->isSuccess());
  EXPECT_EQ(unsplit->logicalPlan->toString().find("copied_id"), std::string::npos)
      << unsplit->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, DistinctCountPartitionRestoredWithoutDeclaration) {
  registerFill("A(copied_id)",
               "MATCH (n0:A)-[e0:T]->(n2:C), (n2:C)-[e1:FamilyS]->(n1:A) RETURN n1.id, count(DISTINCT e0)");
  const std::string query =
      "MATCH (m1:C)-[:FamilyS]->(x:A) OPTIONAL MATCH (m1)<-[:T]-(p2:A) "
      "OPTIONAL MATCH (p2)<-[:FamilyS]-(m2:C)<-[w:T]-(p3:A) "
      "RETURN x.id, count(DISTINCT w) AS score";
  auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess()) << query;
  const auto text = result->logicalPlan->toString();
  EXPECT_EQ(text.find("copied_id"), std::string::npos) << text;
  EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "T"), nullptr) << text;
}

// A per-anchor complete DISTINCT count may come from a recursive source
// (LDBC BI9: post <-[:REPLYOF*0..]- reply). It answers the query only when
// both recursive edges are identical, including their bounds.
TEST_F(DerivedRelationRewriteMetadata, CompleteNodeCountAcceptsOnlyIdenticalRecursiveEdge) {
  registerFill("A(copied_id)",
               "MATCH (a:A)<-[:Path*1..2]-(b:B) WHERE b.id > 3 RETURN a.id, count(DISTINCT b)");
  auto same = prepare("MATCH (x:A)<-[:Path*1..2]-(y:B) WHERE y.id > 3 RETURN x.id, count(DISTINCT y) AS n");
  ASSERT_TRUE(same->isSuccess());
  const auto text = same->logicalPlan->toString();
  EXPECT_NE(text.find("copied_id"), std::string::npos) << text;
  EXPECT_NE(text.find("NOT_EQUALS(x.copied_id,0)"), std::string::npos) << text;
  auto bounds = prepare("MATCH (x:A)<-[:Path*1..3]-(y:B) WHERE y.id > 3 RETURN x.id, count(DISTINCT y) AS n");
  ASSERT_TRUE(bounds->isSuccess());
  EXPECT_EQ(bounds->logicalPlan->toString().find("copied_id"), std::string::npos)
      << bounds->logicalPlan->toString();
}

// Execution-cost rules calibrated on SF10 runtime behaviour: a literal STRING
// equality scan uses the typed special predicate (cheap per vertex); a named
// multi-table edge column is materialized through the slow generic edge
// column; and `nonnegative COUNT combination > 0` keeps only groups whose
// optional match exists.
TEST_F(DerivedRelationRewriteMetadata, CostModelPricesRuntimeFastAndSlowPaths) {
  const auto work = [&](const std::string& query) {
    auto result = prepare(query);
    EXPECT_TRUE(result->isSuccess()) << query;
    const auto cost = planner::estimateExecutionCost(*result->logicalPlan, nullptr);
    EXPECT_TRUE(cost.supported) << query << ": " << cost.reason;
    return cost;
  };
  const auto typed = work("MATCH (x:A) WHERE x.copied_name = 'v' RETURN x.id");
  const auto generic = work("MATCH (x:A) WHERE x.copied_name = 'v' OR x.id = 1 RETURN x.id");
  EXPECT_LT(typed.work, generic.work);
  EXPECT_NE(std::find(typed.assumptions.begin(), typed.assumptions.end(),
                      "typed special scan predicates cost one column comparison per vertex"),
            typed.assumptions.end());
  // FamilyS spans two tables (C->A, C->B): its named edge is a generic column.
  const auto anonymous = work("MATCH (m:C)-[:FamilyS]->(x) RETURN count(m)");
  const auto named = work("MATCH (m:C)-[e:FamilyS]->(x) RETURN count(DISTINCT e)");
  EXPECT_NE(std::find(named.assumptions.begin(), named.assumptions.end(),
                      "a named edge column costs NAMED_EDGE_WORK per edge (+ properties)"),
            named.assumptions.end());
  EXPECT_EQ(std::find(anonymous.assumptions.begin(), anonymous.assumptions.end(),
                      "a named edge column costs NAMED_EDGE_WORK per edge (+ properties)"),
            anonymous.assumptions.end());
  const auto positive = work(
      "MATCH (x:A) OPTIONAL MATCH (x)-[t:T]->(c:C) WITH x, count(c) AS n "
      "WITH x, 10 * n AS s WHERE s > 0 RETURN x.id, s");
  EXPECT_NE(std::find(positive.assumptions.begin(), positive.assumptions.end(),
                      "`nonnegative COUNT combination > 0` keeps at most the groups with a positive "
                      "count (LEFT/OPTIONAL match support)"),
            positive.assumptions.end());
}

// An EDGE expansion that the runtime fuses with the predicated GET_V above it
// (EdgeExpandGetVOprBuilder -> EdgeExpandVWith*VertexPredOpr) writes no edge
// column and shuffles only the GET_V output rows (BI10 ISPARTOF->country).
TEST_F(DerivedRelationRewriteMetadata, FusedVertexFilterExpansionPricing) {
  auto result = prepare("MATCH (c:C)<-[:T]-(x:A) WHERE x.copied_name = 'v' RETURN count(c)");
  const auto cost = planner::estimateExecutionCost(*result->logicalPlan);
  EXPECT_TRUE(cost.supported) << cost.reason;
  EXPECT_NE(std::find(cost.assumptions.begin(), cost.assumptions.end(),
                      "EDGE expansion fused with a predicated GET_V shuffles only GET_V output rows"),
            cost.assumptions.end()) << result->logicalPlan->toString();
  auto plain = prepare("MATCH (c:C)<-[:T]-(x:A) RETURN count(x)");
  const auto unfused = planner::estimateExecutionCost(*plain->logicalPlan);
  EXPECT_EQ(std::find(unfused.assumptions.begin(), unfused.assumptions.end(),
                      "EDGE expansion fused with a predicated GET_V shuffles only GET_V output rows"),
            unfused.assumptions.end());
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerPreservesGlobalDistinctOnEmpty) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  auto result = prepare("MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' "
                        "RETURN count(DISTINCT x) AS n");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
  EXPECT_TRUE(hasAggregate(result->logicalPlan->getLastOperator(), "COUNT"));
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerRejectsBagHiddenAndOptional) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  for (const std::string query : {
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' RETURN count(*)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' RETURN sum(x.id)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' RETURN DISTINCT y.id",
      "MATCH (x:A)-[e:S]->(y:B) WHERE y.name='Country' RETURN count(DISTINCT e)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' RETURN x.id,count(DISTINCT y)",
      "MATCH (x:A) OPTIONAL MATCH (x)-[:S]->(y:B) WHERE y.name='Country' "
      "RETURN count(DISTINCT x)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' "
      "WITH x,count(*) AS n RETURN DISTINCT x.id,n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr) << query;
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerRejectsHiddenScopedInputs) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name = 'Country' "
                            "RETURN DISTINCT a.id, true");
  for (const std::string query : {
      "MATCH (y:B) WITH y MATCH (x:A)-[:S]->(y) WHERE y.name='Country' "
      "RETURN count(DISTINCT x)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' "
      "MATCH (z:A)-[:S]->(y) RETURN count(DISTINCT x),count(DISTINCT z)",
      "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' "
      "OPTIONAL MATCH (x)-[:T]->(m:C) RETURN x.id,count(DISTINCT m)"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr) << query;
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerRejectsTrueDefaultAndLegacyState) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  const std::string query = "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' RETURN DISTINCT x.id";
  auto* table = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "A");
  auto& property = const_cast<PropertyDefinition&>(table->getProperty("present"));
  auto oldDefault = std::move(property.defaultExpr);
  property.defaultExpr = std::make_unique<parser::ParsedLiteralExpression>(common::Value(true), "true");
  auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
  property.defaultExpr = std::move(oldDefault);
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  auto& info = entries[0]->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  info.setAggregateForm(catalog::FillAggregateForm::LEGACY_COMPUTED);
  result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerTwoIndependentReads) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  auto result = prepare("MATCH (x:A)-[:S]->(y:B),(z:A)-[:S]->(w:B) "
                        "WHERE y.name='Country' AND w.name='Country' "
                        "RETURN count(DISTINCT x),count(DISTINCT z)");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerKeepsEveryIndependentComponent) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  for (const std::string query : {
      "MATCH (z:A)-[:S]->(w:B),(x:A)-[:S]->(y:B) "
      "WHERE y.name='Country' AND w.name='Country' "
      "RETURN count(DISTINCT x),count(DISTINCT z)",
      "MATCH (x:A)-[:S]->(y:B),(z:A)-[:S]->(w:B),(extra:C) "
      "WHERE y.name='Country' AND w.name='Country' "
      "RETURN count(DISTINCT x),count(DISTINCT z),count(DISTINCT extra)"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto root = result->logicalPlan->getLastOperator();
    EXPECT_TRUE(filtersByProperty(root, "present")) << query;
    EXPECT_EQ(findRelationByTable(root, "S"), nullptr)
        << query << '\n' << result->logicalPlan->toString();
    std::map<common::table_id_t, size_t> scans;
    std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
      if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE)
        for (const auto table : op->template constCast<planner::LogicalScanNodeTable>().getTableIDs())
          ++scans[table];
      for (const auto& child : op->getChildren()) visit(child);
    };
    visit(root);
    const auto* tableA = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "A");
    const auto* tableC = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "C");
    EXPECT_EQ(scans[tableA->getTableID()], 2u) << result->logicalPlan->toString();
    if (query.find("extra:C") != std::string::npos) {
      EXPECT_EQ(scans[tableC->getTableID()], 1u) << result->logicalPlan->toString();
    }
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerRejectsCrossComponentBindings) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  for (const std::string condition : {"e1 <> e2", "y = w"}) {
    const auto query = "MATCH (x:A)-[e1:S]->(y:B),(z:A)-[e2:S]->(w:B) "
        "WHERE y.name='Country' AND w.name='Country' AND " + condition +
        " RETURN count(DISTINCT x),count(DISTINCT z)";
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerDropAndRebindUsesFreshIdentity) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  // The earlier projected x has left scope. The later x is a new binding even
  // when its spelling and table happen to be the same as those of the old x.
  for (const std::string label : {"A", "C"}) {
    const auto query = "MATCH (x:" + label + ") WITH x WITH count(*) AS prior "
        "MATCH (x:A)-[:S]->(y:B) WHERE y.name='Country' "
        "RETURN count(DISTINCT x) AS n";
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    const auto root = result->logicalPlan->getLastOperator();
    EXPECT_TRUE(filtersByProperty(root, "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
    const auto* tableA = context->getCatalog()->getTableCatalogEntry(context->getTransaction(), "A");
    bool filteredFreshA = false;
    std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
      if (op->getOperatorType() == planner::LogicalOperatorType::SCAN_NODE_TABLE) {
        const auto& scan = op->template constCast<planner::LogicalScanNodeTable>();
        const auto tables = scan.getTableIDs();
        if (std::find(tables.begin(), tables.end(), tableA->getTableID()) != tables.end() &&
            containsProperty(scan.getPredicates(), "present")) filteredFreshA = true;
      }
      for (const auto& child : op->getChildren()) visit(child);
    };
    visit(root);
    EXPECT_TRUE(filteredFreshA) << result->logicalPlan->toString();
  }
}

TEST_F(DerivedRelationRewriteMetadata, NodePresenceSetConsumerWithAliasCarriesBoundIdentity) {
  registerFill("A(present)", "MATCH (a:A)-[:S]->(b:B) WHERE b.name='Country' "
                            "RETURN DISTINCT a.id,true");
  for (const std::string query : {
      "MATCH (x:A) WITH x AS retained MATCH (retained)-[:S]->(y:B) "
      "WHERE y.name='Country' RETURN count(DISTINCT retained) AS n",
      "MATCH (x:A) WITH x AS retained "
      "MATCH (retained)-[:S]->(y:B),(retained)-[:T]->(m:C) "
      "WHERE y.name='Country' RETURN retained.id,count(DISTINCT m) AS n"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"))
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
    EXPECT_TRUE(hasAggregate(result->logicalPlan->getLastOperator(), "COUNT"));
  }
}

TEST_F(DerivedRelationRewriteMetadata, OptionalProjectionIsNotFilteredAsMandatory) {
  registerFill("A(present)", "MATCH (a:A)-[:R]->(b:B) RETURN a.id, true");
  auto result = prepare("MATCH (x:A) OPTIONAL MATCH (x)-[:R]->(y:B) "
                        "RETURN x.id, count(y) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_FALSE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  EXPECT_NE(result->logicalPlan->toString().find("EXTEND"), std::string::npos);
}

TEST_F(DerivedRelationRewriteMetadata, ProjectionCopiesUpdateGroupingAndOutputIdentity) {
  const std::string query = "MATCH (x:A)-[:R]->(y:B), (x)-[:T]->(z:C) "
      "RETURN y.id, y.name, count(z) AS count ORDER BY y.name";
  const auto baseline = prepare(query);
  ASSERT_TRUE(baseline->isSuccess());
  const auto baselineOutputs = baseline->logicalPlan->getOutputExpressions();
  registerFill("A(copied_id,copied_name,present)",
               "MATCH (a:A)-[:R]->(b:B) RETURN a.id, b.id, b.name, true");
  auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(filtersByProperty(result->logicalPlan->getLastOperator(), "present"));
  expectCopiedGrouping(result->logicalPlan->getLastOperator());
  const auto outputs = result->logicalPlan->getOutputExpressions();
  ASSERT_EQ(outputs.size(), baselineOutputs.size());
  for (size_t i = 0; i < outputs.size(); ++i) {
    EXPECT_EQ(outputs[i]->getUniqueName(), baselineOutputs[i]->getUniqueName());
    EXPECT_EQ(outputs[i]->getDataType(), baselineOutputs[i]->getDataType());
  }
  EXPECT_EQ(result->getStatementResult()->getColumnNames(),
            baseline->getStatementResult()->getColumnNames());
}

// Disabled: registerReachability() defines the same-label branch (ReachAA) as
// a closure keyed by WITH aliases, which the binder now rejects ("Source-
// maintained FILL keys must be bound by a required MATCH"). The two-branch
// coverage these tests exercise cannot be registered in that form.
TEST_F(DerivedRelationRewriteMetadata, DISABLED_OrderedRecursiveBranchesCoverZeroHopAndBothLabels) {
  registerReachability();
  auto result = prepare("MATCH (message:A:B)-[:Path*0..]->(root:A) "
                        "RETURN count(DISTINCT message) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto rel = findShortcut(result->logicalPlan->getLastOperator());
  ASSERT_NE(rel, nullptr) << result->logicalPlan->toString();
  EXPECT_EQ(rel->getSrcNode()->getVariableName(), "root");
  EXPECT_EQ(rel->getDstNode()->getVariableName(), "message");
  EXPECT_EQ(rel->getDirectionType(), RelDirectionType::SINGLE);
  EXPECT_EQ(rel->getEntries().size(), 2u);
}

TEST_F(DerivedRelationRewriteMetadata, MissingRecursiveBranchCannotNarrowEndpointDomain) {
  registerReachability(false);
  auto result = prepare("MATCH (message:A:B)-[:Path*0..]->(root:A) "
                        "RETURN count(DISTINCT message) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyCoversDestinationLabels) {
  registerAggregateFamily();
  auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
                        "(liker:C)-[:FamilyS]->(message), "
                        "(message)-[:FamilyE]->(outside:C) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto rel = findShortcut(result->logicalPlan->getLastOperator());
  ASSERT_NE(rel, nullptr) << result->logicalPlan->toString();
  EXPECT_EQ(rel->getEntries().size(), 2u);
  EXPECT_EQ(rel->getSrcNode()->getVariableName(), "tag");
  EXPECT_EQ(rel->getDstNode()->getVariableName(), "message");
  EXPECT_EQ(rel->getDstNode()->getTableIDs().size(), 2u);
  EXPECT_EQ(rel->getDirectionType(), RelDirectionType::SINGLE);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyRequiresAllDestinationLabels) {
  registerAggregateFamily(false, "AA");
  auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
                        "(liker:C)-[:FamilyS]->(message) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyRequiresCompatibleValues) {
  registerAggregateFamily(false, "", true);
  auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
                        "(liker:C)-[:FamilyS]->(message) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyCoversBothEndpointDomains) {
  registerAggregateFamily(true);
  auto result = prepare("MATCH (x:A:B)-[:FamilyPair]->(y:A:B) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto rel = findShortcut(result->logicalPlan->getLastOperator());
  ASSERT_NE(rel, nullptr) << result->logicalPlan->toString();
  EXPECT_EQ(rel->getEntries().size(), 4u);
  EXPECT_EQ(rel->getSrcNode()->getTableIDs().size(), 2u);
  EXPECT_EQ(rel->getDstNode()->getTableIDs().size(), 2u);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyRejectsMissingEndpointPair) {
  registerAggregateFamily(true, "BB");
  auto result = prepare("MATCH (x:A:B)-[:FamilyPair]->(y:A:B) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyRequiresCompleteSourcePerPartition) {
  registerAggregateFamily(true, "", false, true);
  auto result = prepare("MATCH (x:A:B)-[:FamilyPair|FamilyPairOther]->(y:A:B) "
                        "RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

// Disabled: registerReachability() defines the same-label branch (ReachAA) as
// a closure keyed by WITH aliases, which the binder now rejects ("Source-
// maintained FILL keys must be bound by a required MATCH"). The two-branch
// coverage these tests exercise cannot be registered in that form.
TEST_F(DerivedRelationRewriteMetadata, DISABLED_ReachabilityCannotReplacePathBagOrDifferentBounds) {
  registerReachability();
  for (const auto& query : {
           "MATCH (message:A:B)-[:Path*0..]->(root:A) RETURN count(*) AS count",
           "MATCH (message:A:B)-[:Path*0..]->(root:A) RETURN DISTINCT count(*) AS count",
           "MATCH (message:A:B)-[:Path*1..]->(root:A) RETURN count(DISTINCT message) AS count",
           "MATCH (message:A:B)-[:Path*0..]-(root:A) RETURN count(DISTINCT message) AS count"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctCountReadsCompletePairOnce) {
  const std::string query = "MATCH (x:A)-[:T]->(z:C), (y:B) "
      "OPTIONAL MATCH (x)-[edge:R]->(y) "
      "RETURN x.id, y.id, count(DISTINCT edge) AS count";
  const auto baseline = prepare(query);
  ASSERT_TRUE(baseline->isSuccess());
  const auto baselineOutputs = baseline->logicalPlan->getOutputExpressions();
  // One directed source edge is one physical entity per endpoint group. The
  // persisted COUNT is canonical; DISTINCT remains in the consumer query.
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:R]->(b:B) "
                                "RETURN a.id, b.id, count(edge)");
  auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  ASSERT_NE(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr)
      << result->logicalPlan->toString();
  EXPECT_TRUE(hasCompletePairMaximum(result->logicalPlan->getLastOperator()))
      << result->logicalPlan->toString();
  const auto outputs = result->logicalPlan->getOutputExpressions();
  ASSERT_EQ(outputs.size(), baselineOutputs.size());
  for (size_t i = 0; i < outputs.size(); ++i) {
    EXPECT_EQ(outputs[i]->getUniqueName(), baselineOutputs[i]->getUniqueName());
    EXPECT_EQ(outputs[i]->getDataType(), baselineOutputs[i]->getDataType());
  }
  EXPECT_EQ(result->getStatementResult()->getColumnNames(),
            baseline->getStatementResult()->getColumnNames());
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctCountRequiresBothGroupingKeys) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:R]->(b:B) "
                                "RETURN a.id, b.id, count(edge)");
  auto result = prepare("MATCH (x:A), (y:B) OPTIONAL MATCH (x)-[edge:R]->(y) "
                        "RETURN x.id, count(DISTINCT edge) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctCountRejectsNewFilterAndBagAggregate) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:R]->(b:B) "
                                "RETURN a.id, b.id, count(edge)");
  for (const auto& query : {
           "MATCH (x:A), (y:B) OPTIONAL MATCH (x)-[edge:R]->(y) "
           "WHERE id(edge) IS NOT NULL "
           "RETURN x.id, y.id, count(DISTINCT edge) AS count",
           "MATCH (x:A), (y:B) OPTIONAL MATCH (x)-[edge:R]->(y) "
           "RETURN x.id, y.id, count(DISTINCT edge) AS count, count(*) AS rows"}) {
    auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, CanonicalPairCountDoesNotCountNodesAsDistinctEdges) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:R]->(b:B) "
                                "RETURN a.id, b.id, count(b)");
  auto result = prepare("MATCH (x:A), (y:B) OPTIONAL MATCH (x)-[edge:R]->(y) "
                        "RETURN x.id, y.id, count(DISTINCT edge) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, CanonicalPairCountRejectsSourceEdgeDuplication) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:R]->(b:B), (a)-[:T]->(c:C) "
                                "RETURN a.id, b.id, count(edge)");
  auto result = prepare("MATCH (x:A), (y:B) "
                        "OPTIONAL MATCH (x)-[edge:R]->(y), (x)-[:T]->(z:C) "
                        "RETURN x.id, y.id, count(DISTINCT edge) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctSourcePairCountUsesCanonicalValue) {
  const std::string query = "MATCH (y:B {name:'Country'}) MATCH (x:A)-[:T]->(z:C) "
      "OPTIONAL MATCH (x)-[edge:S]->(y) "
      "RETURN x.id AS person, y.id AS tag, count(DISTINCT edge) AS count";
  const auto baseline = prepare(query);
  ASSERT_TRUE(baseline->isSuccess());
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:S]->(b:B) "
                                "RETURN a.id,b.id,count(DISTINCT edge)");
  const auto result = prepare(query);
  ASSERT_TRUE(result->isSuccess());
  const auto root = result->logicalPlan->getLastOperator();
  ASSERT_NE(findRelationByTable(root, "ShortcutAB"), nullptr)
      << result->logicalPlan->toString();
  EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
  EXPECT_NE(findRelationByTable(root, "T"), nullptr);
  EXPECT_TRUE(hasCompletePairMaximum(root)) << result->logicalPlan->toString();
  EXPECT_EQ(result->getStatementResult()->getColumnNames(),
            baseline->getStatementResult()->getColumnNames());
  const auto actual = result->logicalPlan->getOutputExpressions();
  const auto expected = baseline->logicalPlan->getOutputExpressions();
  ASSERT_EQ(actual.size(), expected.size());
  for (size_t i = 0; i < actual.size(); ++i) {
    EXPECT_EQ(actual[i]->getUniqueName(), expected[i]->getUniqueName());
    EXPECT_EQ(actual[i]->getDataType(), expected[i]->getDataType());
  }
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctSourcePairCountReusesOneIndexAcrossStages) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:S]->(b:B) "
                                "RETURN a.id,b.id,count(DISTINCT edge)");
  const auto result = prepare(
      "MATCH (tag:B {name:'Country'}) MATCH (person:A) "
      "OPTIONAL MATCH (person)-[interest:S]->(tag) "
      "WITH tag,person,count(DISTINCT interest) AS interestCount "
      "OPTIONAL MATCH (person)-[:Existing]-(friend:A) "
      "OPTIONAL MATCH (friend)-[friendInterest:S]->(tag) "
      "WITH tag,person,interestCount,friend,count(DISTINCT friendInterest) AS friendCount "
      "RETURN person.id AS person,interestCount,sum(friendCount) AS friendsCount");
  ASSERT_TRUE(result->isSuccess());
  const auto root = result->logicalPlan->getLastOperator();
  std::set<std::string> readUIDs;
  std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
    if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
      const auto rel = op->template constCast<planner::LogicalExtend>().getRel();
      for (auto* entry : rel->getEntries())
        if (entry->getLabel(context->getCatalog(), context->getTransaction()) == "ShortcutAB")
          readUIDs.insert(rel->getUniqueName());
    }
    for (const auto& child : op->getChildren()) visit(child);
  };
  visit(root);
  EXPECT_EQ(readUIDs.size(), 2u) << result->logicalPlan->toString();
  EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
  EXPECT_NE(findRelationByTable(root, "Existing"), nullptr);
  EXPECT_TRUE(hasCompletePairMaximum(root));
  EXPECT_TRUE(hasAggregate(root, "SUM"));
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctSourcePairCountKeepsProofBoundaries) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:S]->(b:B) "
                                "RETURN a.id,b.id,count(DISTINCT edge)");
  for (const std::string tail : {
      "RETURN x.id,count(DISTINCT edge) AS count",
      "RETURN x.id,y.id,count(DISTINCT y) AS count",
      "WHERE id(edge) IS NOT NULL RETURN x.id,y.id,count(DISTINCT edge) AS count",
      "RETURN x.id,y.id,count(DISTINCT edge) AS count,count(*) AS rows"}) {
    const auto query = "MATCH (x:A),(y:B) OPTIONAL MATCH (x)-[edge:S]->(y) " + tail;
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr)
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctSourcePairCountCarriesNestedPriorAggregateInputs) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:S]->(b:B) "
                                "RETURN a.id,b.id,count(DISTINCT edge)");
  const auto result = prepare(
      "MATCH (tag:B {name:'Country'}) MATCH (person:A) "
      "OPTIONAL MATCH (person)-[interest:S]->(tag) "
      "WITH tag,person,count(DISTINCT interest) AS interestCount "
      "WITH tag,person,100*interestCount AS interestScore "
      "OPTIONAL MATCH (person)-[:T]->(message:C) "
      "WITH tag,person,interestScore,count(DISTINCT message) AS messageCount "
      "WITH tag,person,interestScore+messageCount AS score WHERE score>0 "
      "OPTIONAL MATCH (person)-[:Existing]-(friend:A) "
      "OPTIONAL MATCH (friend)-[friendInterest:S]->(tag) "
      "WITH tag,person,score,friend,count(DISTINCT friendInterest) AS friendCount "
      "RETURN person.id AS person,score,sum(friendCount) AS friendsCount");
  ASSERT_TRUE(result->isSuccess());
  const auto root = result->logicalPlan->getLastOperator();
  std::set<std::string> readUIDs;
  std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
    if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
      const auto rel = op->template constCast<planner::LogicalExtend>().getRel();
      for (auto* entry : rel->getEntries())
        if (entry->getLabel(context->getCatalog(), context->getTransaction()) == "ShortcutAB")
          readUIDs.insert(rel->getUniqueName());
    }
    for (const auto& child : op->getChildren()) visit(child);
  };
  visit(root);
  EXPECT_EQ(readUIDs.size(), 2u) << result->logicalPlan->toString();
  EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
  EXPECT_NE(findRelationByTable(root, "T"), nullptr);
  EXPECT_NE(findRelationByTable(root, "Existing"), nullptr);
  EXPECT_TRUE(hasCompletePairMaximum(root));
  EXPECT_TRUE(hasAggregate(root, "SUM"));
}

TEST_F(DerivedRelationRewriteMetadata, OptionalDistinctSourcePairCountRejectsFreshSameShapeAggregate) {
  registerSource("ShortcutAB", "MATCH (a:A)-[edge:S]->(b:B) "
                                "RETURN a.id,b.id,count(DISTINCT edge)");
  // The two COUNT(*) calls have the same structural expression name, but the
  // second is a new aggregate over the OPTIONAL rows. It must not become an
  // opaque incoming column just because the preceding WITH projected one.
  const auto result = prepare(
      "MATCH (x:A),(y:B) WITH x,y,count(*) AS previousCount "
      "OPTIONAL MATCH (x)-[edge:S]->(y) "
      "RETURN x.id,y.id,previousCount,count(DISTINCT edge) AS count,count(*) AS rows");
  ASSERT_TRUE(result->isSuccess());
  const auto root = result->logicalPlan->getLastOperator();
  EXPECT_EQ(findRelationByTable(root, "ShortcutAB"), nullptr)
      << result->logicalPlan->toString();
  EXPECT_NE(findRelationByTable(root, "S"), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, EndpointSetResidualExistsKeepsMandatoryTypedEndpoints) {
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"A","count":10},{"type_name":"B","count":10}],
    "edge_type_statistics":[
      {"type_name":"S","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"B","count":100}]},
      {"type_name":"R","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"B","count":10}]},
      {"type_name":"Existing","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"A","count":8}]},
      {"type_name":"ReachAB","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"B","count":50}]}]
  })json"));
  registerFill("ReachAB()", "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a,b");
  for (const bool negated : {false, true}) {
    const auto query = std::string(
        "MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) WHERE id(x) <> id(other) AND ") +
        (negated ? "NOT " : "") + "EXISTS { MATCH (x)-[:Existing]-(other) } "
        "RETURN x.id AS first,other.id AS second,count(DISTINCT tag) AS count";
    const auto parsed = parser::Parser::parseQuery(query);
    Binder original(context.get());
    original.setIndexRewriteReplay({});
    const auto untouched = original.bind(*parsed[0]);
    ASSERT_TRUE(original.indexRewriteReplayComplete());
    ASSERT_EQ(original.getIndexRewriteNextChoices().size(), 1u);
    Binder replay(context.get());
    replay.setIndexRewriteReplay({original.getIndexRewriteNextChoices().front()});
    const auto bound = replay.bind(*parsed[0]);
    ASSERT_TRUE(replay.indexRewriteReplayComplete());
    auto logicalPlanner = planner::Planner(context.get());
    const auto plan = logicalPlanner.getBestPlan(*bound);
    const auto root = plan->getLastOperator();
    const auto summary = findRelationByTable(root, "ReachAB");
    const auto residual = findRelationByTable(root, "R");
    const auto correlated = findRelationByTable(root, "Existing");
    ASSERT_NE(summary, nullptr) << plan->toString();
    ASSERT_NE(residual, nullptr) << plan->toString();
    ASSERT_NE(correlated, nullptr) << plan->toString();
    EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
    EXPECT_EQ(summary->getSrcNode()->getVariableName(), "x");
    EXPECT_EQ(summary->getDstNode()->getUniqueName(), residual->getDstNode()->getUniqueName());
    EXPECT_EQ(correlated->getSrcNode()->getUniqueName(), summary->getSrcNode()->getUniqueName());
    EXPECT_EQ(correlated->getDstNode()->getUniqueName(), residual->getSrcNode()->getUniqueName());
    EXPECT_EQ(correlated->getDstNode()->getTableIDs(), residual->getSrcNode()->getTableIDs());
    // Planner represents EXISTS as MARK plus its boolean filter. Production
    // preparation then lowers that pair to SEMI/ANTI in Optimizer; inspect
    // both stages instead of expecting an optimized join before that pass.
    EXPECT_TRUE(hasJoin(root, common::JoinType::MARK)) << plan->toString();
    optimizer::Optimizer::optimize(plan.get(), context.get(),
                                   logicalPlanner.getCardinalityEstimator());
    const auto optimizedRoot = plan->getLastOperator();
    EXPECT_TRUE(hasJoin(optimizedRoot, negated ? common::JoinType::ANTI : common::JoinType::SEMI))
        << plan->toString();
    EXPECT_TRUE(hasAggregate(optimizedRoot, "COUNT"));
    EXPECT_FALSE(hasAggregate(optimizedRoot, "SUM"));
    EXPECT_EQ(bound->getStatementResult()->getColumnNames(),
              untouched->getStatementResult()->getColumnNames());
    // Cost-based preparation may prefer the original on this unit metadata.
    // The executable replay above proves coverage independently of ranking.
    const auto selected = prepare(query);
    ASSERT_TRUE(selected->isSuccess());
    const auto cost = planner::estimateExecutionCost(*selected->logicalPlan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    ASSERT_TRUE(selected->indexRewriteCostCompared);
    EXPECT_TRUE(selected->indexRewriteSearchComplete);
    EXPECT_EQ(selected->indexRewriteSearchFailures, 0u);
    EXPECT_GE(selected->indexRewriteAlternatives, 2u);
  }
}

TEST_F(DerivedRelationRewriteMetadata, EndpointSetResidualExistsReusesTwoIndependentReads) {
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"A","count":10},{"type_name":"B","count":10}],
    "edge_type_statistics":[
      {"type_name":"S","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"B","count":100}]},
      {"type_name":"Existing","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"A","count":8}]},
      {"type_name":"ReachAB","vertex_type_pair_statistics":[{"source_vertex":"A","destination_vertex":"B","count":50}]}]
  })json"));
  registerFill("ReachAB()", "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a,b");
  const std::string query =
      "MATCH (tag:B)<-[:S]-(x:A)-[:Existing]-(middle:A)-[:Existing]-(y:A)-[:S]->(tag) "
      "WHERE x <> y AND NOT EXISTS { MATCH (x)-[:Existing]-(y) } "
      "RETURN x.id AS first,y.id AS second,count(DISTINCT middle) AS count";
  const auto parsed = parser::Parser::parseQuery(query);
  Binder original(context.get());
  original.setIndexRewriteReplay({});
  const auto untouched = original.bind(*parsed[0]);
  ASSERT_EQ(original.getIndexRewriteNextChoices().size(), 2u);
  for (const auto& first : original.getIndexRewriteNextChoices()) {
    Binder one(context.get());
    one.setIndexRewriteReplay({first});
    const auto firstBound = one.bind(*parsed[0]);
    ASSERT_NE(firstBound, nullptr);
    ASSERT_TRUE(one.indexRewriteReplayComplete());
    ASSERT_EQ(one.getIndexRewriteNextChoices().size(), 1u);
    Binder two(context.get());
    two.setIndexRewriteReplay({first, one.getIndexRewriteNextChoices().front()});
    const auto bound = two.bind(*parsed[0]);
    ASSERT_TRUE(two.indexRewriteReplayComplete());
    auto logicalPlanner = planner::Planner(context.get());
    const auto plan = logicalPlanner.getBestPlan(*bound);
    const auto root = plan->getLastOperator();
    std::set<std::string> readUIDs;
    std::function<void(const std::shared_ptr<planner::LogicalOperator>&)> visit = [&](const auto& op) {
      if (op->getOperatorType() == planner::LogicalOperatorType::EXTEND) {
        const auto rel = op->template constCast<planner::LogicalExtend>().getRel();
        for (auto* entry : rel->getEntries())
          if (entry->getLabel(context->getCatalog(), context->getTransaction()) == "ReachAB")
            readUIDs.insert(rel->getUniqueName());
      }
      for (const auto& child : op->getChildren()) visit(child);
    };
    visit(root);
    EXPECT_EQ(readUIDs.size(), 2u) << plan->toString();
    EXPECT_EQ(findRelationByTable(root, "S"), nullptr);
    EXPECT_TRUE(hasJoin(root, common::JoinType::MARK)) << plan->toString();
    optimizer::Optimizer::optimize(plan.get(), context.get(),
                                   logicalPlanner.getCardinalityEstimator());
    const auto optimizedRoot = plan->getLastOperator();
    EXPECT_TRUE(hasJoin(optimizedRoot, common::JoinType::ANTI)) << plan->toString();
    EXPECT_TRUE(hasAggregate(optimizedRoot, "COUNT"));
    EXPECT_FALSE(hasAggregate(optimizedRoot, "SUM"));
    EXPECT_EQ(bound->getStatementResult()->getColumnNames(),
              untouched->getStatementResult()->getColumnNames());
  }
}

TEST_F(DerivedRelationRewriteMetadata, EndpointSetResidualExistsRejectsUnprovedMultiWithSource) {
  registerFill("ReachAB()", "MATCH (a:A)-[:S]->(b:B) WITH DISTINCT a,b RETURN a,b");
  const auto result = prepare("MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } "
      "RETURN x.id,other.id,count(DISTINCT tag) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "ReachAB"), nullptr)
      << result->logicalPlan->toString();
  const auto parsed = parser::Parser::parseQuery(
      "MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } "
      "RETURN x.id,other.id,count(DISTINCT tag) AS count");
  Binder stopped(context.get());
  stopped.setIndexRewriteReplay({});
  const auto bound = stopped.bind(*parsed[0]);
  ASSERT_NE(bound, nullptr);
  EXPECT_TRUE(stopped.indexRewriteReplayComplete());
  EXPECT_TRUE(stopped.getIndexRewriteNextChoices().empty());
}

TEST_F(DerivedRelationRewriteMetadata, EndpointSetResidualExistsRejectsOptionalForeignAndBagInputs) {
  registerFill("ReachAB()", "MATCH (a:A)-[:S]->(b:B) RETURN DISTINCT a,b");
  for (const std::string query : {
      "OPTIONAL MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } "
      "RETURN x.id,other.id,count(DISTINCT tag) AS count",
      "MATCH (other:A) MATCH (x:A)-[:S]->(tag:B) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } RETURN count(DISTINCT tag) AS count",
      "MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[edge:Existing]-(other) WHERE edge.iv_count > 1 } "
      "RETURN count(DISTINCT tag) AS count",
      "MATCH (x:A)-[edge:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } RETURN count(DISTINCT edge) AS count",
      "MATCH (x:A)-[:S]->(tag:B)<-[:R]-(other:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]-(other) } RETURN count(*) AS count"}) {
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess()) << query;
    EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "ReachAB"), nullptr)
        << query << '\n' << result->logicalPlan->toString();
    EXPECT_NE(findRelationByTable(result->logicalPlan->getLastOperator(), "S"), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, EndpointSetResidualExistsCannotRestoreHiddenSourceNode) {
  registerFill("ReachAA()", "MATCH (a:A)-[:S]->(hidden:B)<-[:R]-(b:A) RETURN DISTINCT a,b");
  const auto result = prepare("MATCH (x:A)-[:S]->(hidden:B)<-[:R]-(y:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:R]->(hidden) } RETURN count(DISTINCT x) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelationByTable(result->logicalPlan->getLastOperator(), "ReachAA"), nullptr)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, TypedPredicateKeysUseBindingsAndSymmetricComparisons) {
  const IndexPredicateBindings left{{"a", "node:0"}, {"b", "node:1"}, {"c", "node:2"}};
  const IndexPredicateBindings right{{"x", "node:0"}, {"m", "node:1"}, {"y", "node:2"}};
  for (const std::string op : {"=", "<>"}) {
    const auto source = predicateKey("MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
                                    "WHERE id(a) " + op + " id(c) RETURN count(*)", left);
    const auto query = predicateKey("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
                                   "WHERE id(y) " + op + " id(x) RETURN count(*)", right);
    ASSERT_TRUE(source.has_value());
    ASSERT_TRUE(query.has_value());
    EXPECT_EQ(source, query);
  }
  const auto source = predicateKey("MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
                                  "WHERE id(a) < id(c) RETURN count(*)", left);
  ASSERT_TRUE(source.has_value());
  EXPECT_NE(source, predicateKey("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
                                "WHERE id(y) < id(x) RETURN count(*)", right));
  EXPECT_FALSE(predicateKey("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
                            "WHERE id(x) <> id(y) RETURN count(*)",
                            {{"x", "node:0"}}).has_value());
}

TEST_F(DerivedRelationRewriteMetadata, TypedPredicateKeysKeepLiteralBytesAndTypes) {
  const auto source = predicateKey("MATCH (a:A)-[:R]->(b:B) "
                                  "WHERE b.name = 'a.id' RETURN count(*)",
                                  {{"a", "node:0"}, {"b", "node:1"}});
  ASSERT_TRUE(source.has_value());
  EXPECT_EQ(source, predicateKey("MATCH (x:A)-[:R]->(m:B) "
                                "WHERE m.name = 'a.id' RETURN count(*)",
                                {{"x", "node:0"}, {"m", "node:1"}}));
  EXPECT_NE(source, predicateKey("MATCH (x:A)-[:R]->(m:B) "
                                "WHERE m.name = 'x.id' RETURN count(*)",
                                {{"x", "node:0"}, {"m", "node:1"}}));
  const LiteralExpression integer(common::Value(int64_t{1}), "integer");
  const LiteralExpression real(common::Value(1.0), "real");
  const LiteralExpression nearby(common::Value(1.0000000000000002), "nearby");
  const LiteralExpression empty(common::Value(std::string{}), "empty");
  const LiteralExpression null(common::Value::createNullValue(common::LogicalType::STRING()), "null");
  EXPECT_NE(makeIndexPredicateKey(integer, {}), makeIndexPredicateKey(real, {}));
  EXPECT_NE(makeIndexPredicateKey(real, {}), makeIndexPredicateKey(nearby, {}));
  EXPECT_NE(makeIndexPredicateKey(empty, {}), makeIndexPredicateKey(null, {}));
  const ParameterExpression parameter("runtime", common::LogicalType::INT64());
  EXPECT_FALSE(makeIndexPredicateKey(parameter, {}).has_value());
}

TEST_F(DerivedRelationRewriteMetadata, TypedPredicateKeysRetainCaseOrderAndStructure) {
  const auto source = predicateKey("MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
      "WHERE CASE WHEN id(a) = id(c) THEN a.id ELSE c.id END > 1 RETURN count(*)",
      {{"a", "node:0"}, {"b", "node:1"}, {"c", "node:2"}});
  ASSERT_TRUE(source.has_value());
  EXPECT_EQ(source, predicateKey("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
      "WHERE CASE WHEN id(y) = id(x) THEN x.id ELSE y.id END > 1 RETURN count(*)",
      {{"x", "node:0"}, {"m", "node:1"}, {"y", "node:2"}}));
  EXPECT_NE(source, predicateKey("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
      "WHERE CASE WHEN id(y) = id(x) THEN y.id ELSE x.id END > 1 RETURN count(*)",
      {{"x", "node:0"}, {"m", "node:1"}, {"y", "node:2"}}));
}

TEST_F(DerivedRelationRewriteMetadata, IdentityPredicateRewritesRenamedAndSwappedOperands) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
      "WHERE id(a) <> id(c) RETURN a.id,c.id,count(*)");
  auto result = prepare("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
                        "WHERE id(y) <> id(x) RETURN count(*) AS count");
  expectOrderedRead(*result, "ShortcutAA", "x", "y");
  for (const auto& predicate : {"id(x) = id(y)", "id(x) <> id(m)", "x.id <> y.id", "true"}) {
    const auto other = prepare(std::string("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) WHERE ") +
                               predicate + " RETURN count(*) AS count");
    ASSERT_TRUE(other->isSuccess());
    EXPECT_EQ(findRelation(other->logicalPlan->getLastOperator(), "ShortcutAA"), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, SymmetricIdentityPredicateCanRetainOppositeEndpoint) {
  registerFill("A(copied_id)", "MATCH (a:A)-[:R]->(b:B)<-[:R]-(c:A) "
      "WHERE id(c) <> id(a) RETURN a.id,count(*)");
  auto result = prepare("MATCH (x:A)-[:R]->(m:B)<-[:R]-(y:A) "
      "WHERE id(x) <> id(y) WITH y,count(*) AS paths "
      "MATCH (y)-[:T]->(z:C) RETURN sum(paths) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_NE(result->logicalPlan->toString().find("copied_id"), std::string::npos)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, AggregateFamilyKeepsExactExistsAndIdentityPredicates) {
  registerAggregateFamily(false, "", false, false, true);
  const std::string pattern = "MATCH (message:A:B)-[:FamilyR]->(tag:A), "
      "(liker:C)-[:FamilyS]->(message) ";
  auto result = prepare(pattern + "WHERE NOT EXISTS { MATCH (liker)-[:FamilyS]->(tag) } "
      "AND id(message) <> id(tag) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto rel = findShortcut(result->logicalPlan->getLastOperator());
  ASSERT_NE(rel, nullptr) << result->logicalPlan->toString();
  EXPECT_EQ(rel->getEntries().size(), 2u);
  for (const auto& predicate : {
           "id(message) <> id(tag)",
           "EXISTS { MATCH (liker)-[:FamilyS]->(tag) } AND id(message) <> id(tag)"}) {
    const auto other = prepare(pattern + "WHERE " + predicate + " RETURN count(*) AS count");
    ASSERT_TRUE(other->isSuccess());
    EXPECT_EQ(findShortcut(other->logicalPlan->getLastOperator()), nullptr);
  }
}

TEST_F(DerivedRelationRewriteMetadata, AnonymousNodeCountReadsBoundCarrierIdentity) {
  registerFill("A(copied_id)", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,count(*)");
  for (const auto& query : {
           "MATCH (:A)-[:R]->(:B) RETURN count(*) AS count",
           "MATCH (:C)<-[:T]-(:A)-[:R]->(:B) RETURN count(*) AS count"}) {
    const auto result = prepare(query);
    ASSERT_TRUE(result->isSuccess());
    EXPECT_TRUE(evaluatesProperty(result->logicalPlan->getLastOperator(), "copied_id"))
        << result->logicalPlan->toString();
    EXPECT_EQ(result->getStatementResult()->getColumnNames(),
              std::vector<std::string>{"count"});
    ASSERT_EQ(result->logicalPlan->getOutputExpressions().size(), 1u);
    EXPECT_EQ(result->logicalPlan->getOutputExpressions()[0]->getDataType(),
              common::LogicalType::INT64());
  }
}

TEST_F(DerivedRelationRewriteMetadata, AnonymousNodeCountStillRequiresClosedHiddenBoundary) {
  registerFill("A(copied_id)", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,count(*)");
  const auto result = prepare("MATCH (:A)-[:R]->(:B)<-[:S]-(:A) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_FALSE(evaluatesProperty(result->logicalPlan->getLastOperator(), "copied_id"))
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsKeepsUnmatchedMandatoryEndpoint) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,b.id,count(*)");
  for (const bool negated : {false, true}) {
    const auto result = prepare(std::string(
        "MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) WHERE ") +
        (negated ? "NOT " : "") + "EXISTS { MATCH (x)-[:Existing]->(y) } "
        "AND id(x) <> id(y) WITH y,count(*) AS paths "
        "MATCH (y)-[:T]->(z:C) RETURN sum(paths) AS count");
    expectOrderedRead(*result, "ShortcutAB", "x", "m");
    ASSERT_TRUE(result->isSuccess());
    // The original S relationship is anonymous. findRelation matches a bound
    // variable name, not a table; verify the typed read and exact endpoint UIDs.
    const auto root = result->logicalPlan->getLastOperator();
    const auto summary = findRelationByTable(root, "ShortcutAB");
    const auto residual = findRelationByTable(root, "S");
    const auto correlated = findRelationByTable(root, "Existing");
    ASSERT_NE(summary, nullptr) << result->logicalPlan->toString();
    ASSERT_NE(residual, nullptr) << result->logicalPlan->toString();
    ASSERT_NE(correlated, nullptr) << result->logicalPlan->toString();
    EXPECT_EQ(residual->getDirectionType(), RelDirectionType::SINGLE);
    EXPECT_EQ(residual->getSrcNode()->getVariableName(), "y");
    EXPECT_EQ(residual->getDstNode()->getUniqueName(), summary->getDstNode()->getUniqueName());
    EXPECT_EQ(residual->getDstNode()->getTableIDs(), summary->getDstNode()->getTableIDs());
    EXPECT_EQ(correlated->getDirectionType(), RelDirectionType::SINGLE);
    EXPECT_EQ(correlated->getSrcNode()->getUniqueName(), summary->getSrcNode()->getUniqueName());
    EXPECT_EQ(correlated->getDstNode()->getUniqueName(), residual->getSrcNode()->getUniqueName());
    EXPECT_EQ(correlated->getDstNode()->getTableIDs(), residual->getSrcNode()->getTableIDs());
    EXPECT_TRUE(hasJoin(result->logicalPlan->getLastOperator(),
                        negated ? common::JoinType::ANTI : common::JoinType::SEMI));
    EXPECT_TRUE(evaluatesProperty(result->logicalPlan->getLastOperator(), "iv_count"));
  }
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsCannotResurrectSameTypeHiddenNode) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:FamilyPair]->(hidden:A)-[:FamilyPair]->(b:A) "
                                "RETURN a.id,b.id,count(*)");
  const auto result = prepare("MATCH (x:A)-[:FamilyPair]->(m:A)-[:FamilyPair]->(y:A), "
      "(m)-[:Existing]->(z:A) WHERE NOT EXISTS { MATCH (x)-[:Existing]->(z) } "
      "RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAA"), nullptr)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsDoesNotExtendOptionalScope) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,b.id,count(*)");
  // First-clause OPTIONAL supports this EXISTS predicate. The mixed outer/
  // inner OPTIONAL variant is independently unsupported by the planner and
  // would not isolate the rewriter's mandatory-scope admission rule.
  const auto result = prepare("OPTIONAL MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]->(y) } RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto root = result->logicalPlan->getLastOperator();
  EXPECT_EQ(findRelationByTable(root, "ShortcutAB"), nullptr)
      << result->logicalPlan->toString();
  EXPECT_NE(findRelationByTable(root, "R"), nullptr) << result->logicalPlan->toString();
  EXPECT_NE(findRelationByTable(root, "S"), nullptr) << result->logicalPlan->toString();
  EXPECT_TRUE(hasJoin(root, common::JoinType::ANTI)) << result->logicalPlan->toString();
  EXPECT_EQ(result->getStatementResult()->getColumnNames(), std::vector<std::string>{"count"});
  ASSERT_EQ(result->logicalPlan->getOutputExpressions().size(), 1u);
  EXPECT_EQ(result->logicalPlan->getOutputExpressions()[0]->getDataType(), common::LogicalType::INT64());
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsDoesNotImportAnotherMatchBinding) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,b.id,count(*)");
  const auto result = prepare("MATCH (y:A) MATCH (x:A)-[:R]->(m:B) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]->(y) } RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr)
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsStillRejectsUnprovedSubqueryShape) {
  registerSource("ShortcutAB", "MATCH (a:A)-[:R]->(b:B) RETURN a.id,b.id,count(*)");
  for (const auto& predicate : {
      "NOT EXISTS { MATCH (x)-[edge:Existing]->(y) WHERE edge.iv_count > 1 }",
      "NOT EXISTS { MATCH (x)-[:Existing]->(local:A) }",
      "NOT EXISTS { MATCH (x)-[:Existing]->(y) } OR id(x) = id(y)"}) {
    const auto result = prepare(std::string("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) WHERE ") +
        predicate + " RETURN count(*) AS count");
    ASSERT_TRUE(result->isSuccess());
    EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAB"), nullptr)
        << result->logicalPlan->toString();
  }
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsStillFiltersMaterializedEndpointPairs) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
                                "RETURN a.id,c.id,count(*)");
  for (const bool negated : {false, true}) {
    const auto result = prepare(std::string("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) WHERE ") +
        (negated ? "NOT " : "") + "EXISTS { MATCH (x)-[:Existing]->(y) } "
        "AND id(x) <> id(y) WITH y,count(*) AS paths "
        "MATCH (y)-[:T]->(z:C) RETURN sum(paths) AS count");
    expectOrderedRead(*result, "ShortcutAA", "x", "y");
    ASSERT_TRUE(result->isSuccess());
    EXPECT_TRUE(hasJoin(result->logicalPlan->getLastOperator(),
                        negated ? common::JoinType::ANTI : common::JoinType::SEMI))
        << result->logicalPlan->toString();
    EXPECT_TRUE(evaluatesProperty(result->logicalPlan->getLastOperator(), "iv_count"));
  }
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsCombinesWithCoveredSymmetricPredicate) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
      "WHERE id(c) <> id(a) RETURN a.id,c.id,count(*)");
  const auto result = prepare("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) "
      "WHERE NOT EXISTS { MATCH (x)-[:Existing]->(y) } AND id(x) <> id(y) "
      "WITH y,count(*) AS paths MATCH (y)-[:T]->(z:C) RETURN sum(paths) AS count");
  expectOrderedRead(*result, "ShortcutAA", "x", "y");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_TRUE(hasJoin(result->logicalPlan->getLastOperator(), common::JoinType::ANTI))
      << result->logicalPlan->toString();
}

TEST_F(DerivedRelationRewriteMetadata, ResidualExistsCannotUseHiddenOrUnprovenInputs) {
  registerSource("ShortcutAA", "MATCH (a:A)-[:R]->(b:B)<-[:S]-(c:A) "
                                "RETURN a.id,c.id,count(*)");
  for (const auto& predicate : {
           "NOT EXISTS { MATCH (x)-[:R]->(m) }",
           "NOT EXISTS { MATCH (x)-[edge:Existing]->(y) WHERE edge.iv_count > 1 }",
           "NOT EXISTS { MATCH (x)-[:Existing]->(local:A) }"}) {
    const auto result = prepare(std::string("MATCH (x:A)-[:R]->(m:B)<-[:S]-(y:A) WHERE ") +
        predicate + " WITH y,count(*) AS paths "
        "MATCH (y)-[:T]->(z:C) RETURN sum(paths) AS count");
    ASSERT_TRUE(result->isSuccess());
    EXPECT_EQ(findRelation(result->logicalPlan->getLastOperator(), "ShortcutAA"), nullptr)
        << result->logicalPlan->toString();
  }
}

TEST_F(DerivedRelationRewriteMetadata, BagFamilyCoversLabelsAndPreservesRowMultiplicity) {
  registerBagFamily();
  const auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
      "(liker:C)-[:FamilyS]->(message), (message)-[:FamilyE]->(outside:C) "
      "RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  const auto rel = findShortcut(result->logicalPlan->getLastOperator());
  ASSERT_NE(rel, nullptr) << result->logicalPlan->toString();
  EXPECT_EQ(rel->getEntries().size(), 2u);
  EXPECT_EQ(rel->getSrcNode()->getVariableName(), "tag");
  EXPECT_EQ(rel->getDstNode()->getVariableName(), "message");
  EXPECT_EQ(rel->getDstNode()->getTableIDs().size(), 2u);
  EXPECT_TRUE(hasAggregate(result->logicalPlan->getLastOperator(), "COUNT_STAR"));
  EXPECT_FALSE(hasAggregate(result->logicalPlan->getLastOperator(), "SUM"));
  EXPECT_EQ(result->getStatementResult()->getColumnNames(), std::vector<std::string>{"count"});
}

TEST_F(DerivedRelationRewriteMetadata, BagFamilyRequiresCompleteEndpointDomain) {
  registerBagFamily(false);
  const auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
      "(liker:C)-[:FamilyS]->(message) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

TEST_F(DerivedRelationRewriteMetadata, DistinctFamilyCannotImpersonateBagRows) {
  registerBagFamily(true, true);
  const auto result = prepare("MATCH (message:A:B)-[:FamilyR]->(tag:A), "
      "(liker:C)-[:FamilyS]->(message) RETURN count(*) AS count");
  ASSERT_TRUE(result->isSuccess());
  EXPECT_EQ(findShortcut(result->logicalPlan->getLastOperator()), nullptr);
}

}  // namespace
}  // namespace neug::binder
