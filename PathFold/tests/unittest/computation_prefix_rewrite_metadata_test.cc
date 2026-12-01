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
// Production implicit rewriting with an in-memory catalog only. No DB is
// opened, FILL executed, or graph query run.
#include <gtest/gtest.h>
#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <string_view>
#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/expression/index_predicate_key.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/execution_cost.h"

namespace neug::binder {
namespace {
class ComputationPrefixRewriteMetadata : public ::testing::Test {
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
          property_name: aaa_short_count
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: aaa_short_present
          property_type:
            primitive_type: DT_BOOL
        - property_id: 3
          property_name: zzz_full_count
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 4
          property_name: zzz_full_present
          property_type:
            primitive_type: DT_BOOL
      primary_keys: [id]
  edge_types:
    - type_name: KNOWS
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 1
          property_name: present
          property_type:
            primitive_type: DT_BOOL
    - type_name: R
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties: []
    - type_name: SUMMARY
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 1
          property_name: n
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: present
          property_type:
            primitive_type: DT_BOOL
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }
  const std::string prefix =
      "MATCH (a:Person)-[:KNOWS]->(b:Person) "
      "OPTIONAL MATCH (a)-[:R]->(m:Person)-[:R]->(b) "
      "WITH a, b, COUNT(m) AS n "
      "WITH a, b, n, ROUND(40.0 - SQRT(n), 0) AS score ";
  const std::string weight =
      "CASE WHEN n = 0 THEN 1000.0 ELSE CASE WHEN score > 1.0 THEN score ELSE "
      "1.0 END END";
  void fill(bool ready = true, bool existing = false) {
    const auto text = std::string("FILL ") +
                      (existing ? "KNOWS(weight,present)" : "SUMMARY(weight,present)") +
                      " FROM (" + prefix + "WITH a AS ka, b AS kb, " + weight +
                      " AS value "
                      "RETURN ka.id, kb.id, value, true)";
    auto parsed = parser::Parser::parseQuery(text);
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    if (ready)
      context->getCatalog()->markExtendedIndexReady(entries[0]->getName());
  }
  std::string plan(const std::string& query) {
    auto prepared = context->prepare(query);
    EXPECT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
    if (!prepared->isSuccess())
      return prepared->getErrorMessage();
    return prepared->logicalPlan->toString();
  }
  std::string original() {
    return prefix + "RETURN a, b, " + weight + " AS result";
  }
  void expectRewrite(const std::string& query,
                     const std::string& target = "SUMMARY") {
    const auto text = plan(query);
    EXPECT_NE(text.find(target), std::string::npos) << text;
    EXPECT_EQ(text.find("AGGREGATE["), std::string::npos) << text;
    EXPECT_EQ(text.find("Join Type: LEFT"), std::string::npos) << text;
    EXPECT_NE(text.find("DISTINCT["), std::string::npos) << text;
  }
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

class ComputationPrefixCostChoice : public ComputationPrefixRewriteMetadata {
 protected:
  void SetUp() override {
    ComputationPrefixRewriteMetadata::SetUp();
    metadata->updateStats(std::string(R"json({
      "vertex_type_statistics": [{"type_name":"Person","count":100}],
      "edge_type_statistics": [
        {"type_name":"R","vertex_type_pair_statistics":[
          {"source_vertex":"Person","destination_vertex":"Person","count":10000}]},
        {"type_name":"KNOWS","vertex_type_pair_statistics":[
          {"source_vertex":"Person","destination_vertex":"Person","count":10000}]}]
    })json"));
  }
  const std::string first =
      "MATCH (a:Person)-[:R]->(m:Person) WITH a,COUNT(m) AS n ";
  const std::string second = "MATCH (a)-[:KNOWS]->(b:Person) ";
  // MAX uses the supported source-recompute route for this staged prefix;
  // a native additive COUNT/SUM view cannot maintain MATCH after aggregation.
  std::string request() const {
    return first + second +
        "WITH a,MAX(n) AS perPerson RETURN SUM(perPerson) AS total";
  }
  void registerPrefixes(bool fullReady = true) {
    const std::vector<std::string> definitions{
        "FILL Person(aaa_short_count,aaa_short_present) FROM (" + first +
            "RETURN a.id,n,true)",
        "FILL Person(zzz_full_count,zzz_full_present) FROM (" + first + second +
            "WITH a,MAX(n) AS total RETURN a.id,total,true)"};
    for (const auto& definition : definitions) {
      auto parsed = parser::Parser::parseQuery(definition);
      Binder binder(context.get());
      ASSERT_NO_THROW(binder.bind(*parsed[0]));
    }
    const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
    ASSERT_EQ(entries.size(), 2u);
    for (const auto* entry : entries)
      if (fullReady || entry->getName().find("zzz_full_count") == std::string::npos)
        context->getCatalog()->markExtendedIndexReady(entry->getName());
  }
};

TEST_F(ComputationPrefixCostChoice, ReplayDiscoversBothCompetingLegalPrefixes) {
  registerPrefixes();
  auto parsed = parser::Parser::parseQuery(request());
  Binder discover(context.get());
  discover.setIndexRewriteReplay({});
  auto original = discover.bind(*parsed[0]);
  ASSERT_TRUE(discover.indexRewriteReplayComplete());
  const auto choices = discover.getIndexRewriteNextChoices();
  std::vector<std::string> prefixes;
  for (const auto& choice : choices)
    if (choice.starts_with("computation-prefix/")) prefixes.push_back(choice);
  ASSERT_EQ(prefixes.size(), 2u);
  EXPECT_NE(prefixes[0], prefixes[1]);
  const auto& untouched = original->constCast<BoundRegularQuery>();
  EXPECT_EQ(untouched.getSingleQuery(0)->getNumQueryParts(), 3u);
  for (const auto& choice : prefixes) {
    Binder replay(context.get());
    replay.setIndexRewriteReplay({choice});
    EXPECT_NO_THROW(replay.bind(*parsed[0]));
    EXPECT_TRUE(replay.indexRewriteReplayComplete()) << choice;
  }
}

TEST_F(ComputationPrefixCostChoice, LaterFullPrefixCompetesWithEarlierShortPrefix) {
  registerPrefixes();
  const auto prepared = context->prepare(request());
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  EXPECT_TRUE(prepared->indexRewriteSearchComplete);
  EXPECT_EQ(prepared->indexRewriteSearchFailures, 0u);
  EXPECT_GE(prepared->indexRewriteAlternatives, 3u);
  const auto text = prepared->logicalPlan->toString();
  EXPECT_EQ(text.find("-R,"), std::string::npos) << text;
  EXPECT_EQ(text.find("-KNOWS,"), std::string::npos) << text;
  EXPECT_NE(text.find("zzz_full_count"), std::string::npos) << text;
  EXPECT_NE(text.find("AGGREGATE[Group By []"), std::string::npos) << text;
}

TEST_F(ComputationPrefixCostChoice, BuildingFullPrefixIsNotAReplayChoice) {
  registerPrefixes(false);
  auto parsed = parser::Parser::parseQuery(request());
  Binder discover(context.get());
  discover.setIndexRewriteReplay({});
  ASSERT_NO_THROW(discover.bind(*parsed[0]));
  size_t prefixes = 0;
  for (const auto& choice : discover.getIndexRewriteNextChoices()) {
    if (!choice.starts_with("computation-prefix/")) continue;
    ++prefixes;
    EXPECT_EQ(choice.find("zzz_full_count"), std::string::npos);
  }
  EXPECT_EQ(prefixes, 1u);
}

TEST_F(ComputationPrefixCostChoice, UniqueNodeCarrierOmitsOnlyInjectedDistinct) {
  registerPrefixes();
  const auto prepared = context->prepare(request());
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  const auto text = prepared->logicalPlan->toString();
  EXPECT_NE(text.find("zzz_full_count"), std::string::npos) << text;
  EXPECT_EQ(text.find("DISTINCT["), std::string::npos) << text;
  EXPECT_NE(text.find("AGGREGATE[Group By []"), std::string::npos) << text;
  const auto userDistinct = context->prepare(
      "MATCH(a:Person) RETURN DISTINCT a.zzz_full_count AS value");
  ASSERT_TRUE(userDistinct->isSuccess()) << userDistinct->getErrorMessage();
  EXPECT_NE(userDistinct->logicalPlan->toString().find("DISTINCT["), std::string::npos);
}

TEST_F(ComputationPrefixCostChoice, TypedBooleanPredicateSyntaxHasIdenticalCost) {
  std::string reference;
  uint64_t referenceCost = 0;
  for (const auto& input : {
      "MATCH(a:Person) WHERE a.zzz_full_present RETURN a.id",
      "MATCH(a:Person) WHERE a.zzz_full_present=true RETURN a.id",
      "MATCH(a:Person) WHERE true=a.zzz_full_present RETURN a.id",
      "MATCH(a:Person {zzz_full_present:true}) RETURN a.id"}) {
    const auto prepared = context->prepare(input);
    ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
    EXPECT_EQ(prepared->indexRewriteAlternatives, 0u);
    const auto text = prepared->logicalPlan->toString();
    const auto cost = planner::estimateExecutionCost(*prepared->logicalPlan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    EXPECT_EQ(text.find("EQUALS("), std::string::npos) << text;
    if (reference.empty()) {
      reference = text;
      referenceCost = cost.work;
    } else {
      EXPECT_EQ(text, reference);
      EXPECT_EQ(cost.work, referenceCost);
    }
  }
}

TEST_F(ComputationPrefixCostChoice, BooleanPredicateDoesNotMutateSharedProjectionOrFalseComparison) {
  const auto input = parser::Parser::parseQuery(
      "MATCH(a:Person) WHERE (a.zzz_full_present=true) AND a.id>1 "
      "RETURN a.zzz_full_present=true AS original_expression");
  Binder binder(context.get());
  binder.setAllowIndexRewrite(false);
  const auto bound = binder.bind(*input[0]);
  const auto* part = bound->constCast<BoundRegularQuery>().getSingleQuery(0)->getQueryPart(0);
  const auto predicate = part->getReadingClause(0)->getPredicate();
  ASSERT_EQ(predicate->expressionType, common::ExpressionType::AND);
  EXPECT_EQ(predicate->getChild(0)->expressionType, common::ExpressionType::PROPERTY);
  EXPECT_EQ(part->getProjectionBody()->getProjectionExpressions()[0]->expressionType,
            common::ExpressionType::EQUALS);
  EXPECT_EQ(part->getProjectionBody()->getProjectionExpressions()[0]->getAlias(), "original_expression");
  const auto negative = context->prepare(
      "MATCH(a:Person) WHERE a.zzz_full_present=false RETURN a.id");
  ASSERT_TRUE(negative->isSuccess()) << negative->getErrorMessage();
  EXPECT_NE(negative->logicalPlan->toString().find("EQUALS("), std::string::npos);
}

// Construct the old serialized v1 equality form without calling the new
// canonicalizer. Literal payloads still come from the real Value serializer.
std::string oldBooleanEquality(const std::string& left, const std::string& right) {
  const auto field = [](const std::string& value) {
    return std::to_string(value.size()) + ":" + value;
  };
  constexpr std::string_view prefix = "@typed-predicate-v1:";
  std::vector<std::string> children{left.substr(prefix.size()), right.substr(prefix.size())};
  std::sort(children.begin(), children.end());
  return std::string(prefix) + field(std::to_string(static_cast<uint32_t>(common::ExpressionType::EQUALS))) +
      field("BOOL") + field(children[0]) + field(children[1]);
}

TEST_F(ComputationPrefixCostChoice, LegacyTypedBooleanKeysPreserveOpaqueAndLiteralBoundaries) {
  PropertyExpression property(common::LogicalType::BOOL(), "x:4:BOOL@typed-predicate-v1:", "carrier", "a");
  PropertyExpression other(common::LogicalType::BOOL(), "x", "carrier", "a");
  const auto bare = makeIndexPredicateKey(property, {{"carrier", "node:0"}});
  const auto distinct = makeIndexPredicateKey(other, {{"carrier", "node:0"}});
  ASSERT_TRUE(bare); ASSERT_TRUE(distinct); EXPECT_NE(*bare, *distinct);
  LiteralExpression yes(common::Value(true), "True"), no(common::Value(false), "False");
  LiteralExpression null(common::Value::createNullValue(common::LogicalType::BOOL()), "NULL");
  const auto trueKey = *makeIndexPredicateKey(yes, {});
  const auto falseKey = *makeIndexPredicateKey(no, {});
  const auto nullKey = *makeIndexPredicateKey(null, {});
  const auto legacy = oldBooleanEquality(*bare, trueKey);
  EXPECT_EQ(normalizeIndexPredicateKey(legacy), *bare);
  EXPECT_EQ(normalizeIndexPredicateKey(*bare), *bare);
  EXPECT_EQ(normalizeIndexPredicateKey(oldBooleanEquality(*bare, falseKey)),
            oldBooleanEquality(*bare, falseKey));
  EXPECT_EQ(normalizeIndexPredicateKey(oldBooleanEquality(*bare, nullKey)),
            oldBooleanEquality(*bare, nullKey));
  PropertyExpression integer(common::LogicalType::INT64(), "x", "carrier", "a");
  const auto nonBoolean = oldBooleanEquality(*makeIndexPredicateKey(integer, {{"carrier", "node:0"}}), trueKey);
  EXPECT_EQ(normalizeIndexPredicateKey(nonBoolean), nonBoolean);
  const auto unknownChild = oldBooleanEquality("@typed-predicate-v1:3:9994:BOOL", trueKey);
  EXPECT_EQ(normalizeIndexPredicateKey(unknownChild), unknownChild);
  for (const auto& invalid : {legacy + "junk", legacy.substr(0, legacy.size() - 1),
       std::string("@typed-predicate-v1:99999999999999999999999999999:x"),
       std::string("@typed-predicate-v1:3:9994:BOOL"),
       std::string("@typed-predicate-v2:opaque"), std::string("@staged-count-sum-fill-v1")})
    EXPECT_EQ(normalizeIndexPredicateKey(invalid), invalid);
}

TEST_F(ComputationPrefixCostChoice, RestoredOldEqualityAndBareBooleanFillKeysBothMatch) {
  const auto definition = parser::Parser::parseQuery(
      "FILL Person(zzz_full_count) FROM (MATCH(a:Person)-[:R]->(m:Person) "
      "WHERE a.aaa_short_present=true RETURN a.id,COUNT(*))");
  Binder registrar(context.get());
  ASSERT_NO_THROW(registrar.bind(*definition[0]));
  auto* catalog = context->getCatalog();
  auto entries = catalog->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  catalog->markExtendedIndexReady(entries[0]->getName());
  const auto verify = [&] {
    for (const auto& query : {
        "MATCH(x:Person)-[:R]->(y:Person) WHERE x.aaa_short_present RETURN COUNT(*) AS total",
        "MATCH(x:Person)-[:R]->(y:Person) WHERE x.aaa_short_present=true RETURN COUNT(*) AS total",
        "MATCH(x:Person {aaa_short_present:true})-[:R]->(y:Person) RETURN COUNT(*) AS total"}) {
      const auto prepared = context->prepare(query);
      ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
      EXPECT_NE(prepared->logicalPlan->toString().find("zzz_full_count"), std::string::npos);
      EXPECT_EQ(prepared->indexRewriteSearchFailures, 0u);
    }
  };
  verify();
  auto& info = entries[0]->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
  auto& templates = const_cast<std::vector<std::string>&>(info.getPredicateTemplates());
  const auto found = std::find_if(templates.begin(), templates.end(), [](const auto& key) {
    return key.starts_with("@typed-predicate-v1:");
  });
  ASSERT_NE(found, templates.end());
  const auto canonical = *found;
  LiteralExpression yes(common::Value(true), "True");
  // Test-only injection models a catalog written before normalization. The
  // actual checkpoint/restore path must upgrade it without a wire change.
  *found = oldBooleanEquality(canonical, *makeIndexPredicateKey(yes, {}));
  char directory[] = "/tmp/neug-prefix-boolean-restore-XXXXXX";
  ASSERT_NE(mkdtemp(directory), nullptr);
  struct Cleanup { std::filesystem::path path; ~Cleanup() { std::filesystem::remove_all(path); } } cleanup{directory};
  for (size_t round = 0; round < 2; ++round) {
    catalog->checkpointIndexes(directory, nullptr);
    catalog->restoreIndexesFromFile(directory, nullptr);
    entries = catalog->getExtendedIndexEntries(context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& restored = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>().getPredicateTemplates();
    EXPECT_NE(std::find(restored.begin(), restored.end(), canonical), restored.end());
    verify();
  }
}

TEST_F(ComputationPrefixRewriteMetadata,
       OptionalCountCasePipelineUsesDerivedCarrier) {
  fill();
  expectRewrite(original());
}
TEST_F(ComputationPrefixRewriteMetadata,
       AlphaRenamedGraphAndScalarBindingsMatch) {
  fill();
  expectRewrite(
      "MATCH (x:Person)-[:KNOWS]->(y:Person) OPTIONAL MATCH "
      "(x)-[:R]->(z:Person)-[:R]->(y) "
      "WITH x,y,count(z) AS number WITH x,y,number,ROUND(40.0-SQRT(number),0) "
      "AS intermediate "
      "RETURN x,y,CASE WHEN number=0 THEN 1000.0 ELSE CASE WHEN "
      "intermediate>1.0 THEN intermediate ELSE 1.0 END END AS renamed");
}
TEST_F(ComputationPrefixRewriteMetadata, PrefixResultFlowsIntoSuffixAggregate) {
  fill();
  const auto text =
      plan(prefix + "WITH a,b," + weight + " AS v RETURN SUM(v) AS total");
  EXPECT_NE(text.find("SUMMARY"), std::string::npos) << text;
  EXPECT_EQ(text.find("Join Type: LEFT"), std::string::npos) << text;
  EXPECT_NE(text.find("AGGREGATE["), std::string::npos) << text;
}
TEST_F(ComputationPrefixRewriteMetadata,
       ExistingEdgeRetainsPresenceAndDeduplicatesKeys) {
  fill(true, true);
  expectRewrite(original(), "KNOWS");
  EXPECT_NE(plan(original()).find("present"), std::string::npos);
}
TEST_F(ComputationPrefixRewriteMetadata, BuildingIndexIsNotRead) {
  fill(false);
  EXPECT_EQ(plan(original()).find("SUMMARY"), std::string::npos);
}
TEST_F(ComputationPrefixRewriteMetadata, ChangedOptionalityIsNotEquivalent) {
  fill();
  auto query = original();
  query.replace(query.find("OPTIONAL MATCH"), 14, "MATCH");
  EXPECT_EQ(plan(query).find("SUMMARY"), std::string::npos);
}
TEST_F(ComputationPrefixRewriteMetadata,
       ChangedNonlinearFinalizerIsNotEquivalent) {
  fill();
  auto query = original();
  query.replace(query.find("1000.0"), 6, "2000.0");
  EXPECT_EQ(plan(query).find("SUMMARY"), std::string::npos);
}
TEST_F(ComputationPrefixRewriteMetadata,
       DifferentCountNullSemanticsIsNotEquivalent) {
  fill();
  auto query = original();
  query.replace(query.find("COUNT(m)"), 8, "COUNT(*)");
  EXPECT_EQ(plan(query).find("SUMMARY"), std::string::npos);
}
TEST_F(ComputationPrefixRewriteMetadata, DoesNotCollapseRowsAfterDroppingKeys) {
  fill();
  EXPECT_EQ(plan(prefix + "RETURN " + weight + " AS result").find("SUMMARY"),
            std::string::npos);
}

TEST_F(ComputationPrefixRewriteMetadata,
       IntermediateDistinctRetainsItsWholeKeyDomain) {
  const auto parsed = parser::Parser::parseQuery(
      "FILL SUMMARY(n) FROM ("
      "MATCH (a:Person)-[:KNOWS]->(b:Person), (a)-[:R]->(m:Person) "
      "WITH DISTINCT a,b,m WITH a,b,count(*) AS value "
      "RETURN a.id,b.id,value)");
  Binder binder(context.get());
  ASSERT_NO_THROW(binder.bind(*parsed[0]));
  const auto entries =
      context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  context->getCatalog()->markExtendedIndexReady(entries[0]->getName());

  // The registered count measures distinct (a,b,m) groups. Repeating b under
  // another alias gives the same projection width but only distinct (a,b)
  // groups, so the count can change from multiple rows to one per endpoint.
  const auto text = plan(
      "MATCH (x:Person)-[:KNOWS]->(y:Person), (x)-[:R]->(z:Person) "
      "WITH DISTINCT x,y,y AS duplicate WITH x,y,count(*) AS result "
      "RETURN x,y,result");
  EXPECT_EQ(text.find("SUMMARY"), std::string::npos) << text;
  EXPECT_NE(text.find("AGGREGATE["), std::string::npos) << text;
}
TEST_F(ComputationPrefixRewriteMetadata,
       RecursiveOptionalPrefixPreservesPathDomain) {
  const auto stages =
      std::string("MATCH (a:Person)-[:KNOWS]->(b:Person) ") +
      "OPTIONAL MATCH (a)-[:R*0..2]->(b) WITH a,b,SUM(1.0) AS w ";
  auto parsed = parser::Parser::parseQuery(
      "FILL SUMMARY(weight) FROM (" + stages +
      "WITH a,b,1.0/(w+1.0) AS value RETURN a.id,b.id,value)");
  Binder binder(context.get());
  ASSERT_NO_THROW(binder.bind(*parsed[0]));
  for (auto* entry : context->getCatalog()->getExtendedIndexEntries(
           context->getTransaction()))
    context->getCatalog()->markExtendedIndexReady(entry->getName());
  expectRewrite(stages + "RETURN a,b,1.0/(w+1.0) AS weight");
  auto differentBounds = stages;
  differentBounds.replace(differentBounds.find("0..2"), 4, "1..2");
  EXPECT_EQ(plan(differentBounds + "RETURN a,b,1.0/(w+1.0) AS weight")
                .find("SUMMARY"),
            std::string::npos);
  auto differentDirection = stages;
  differentDirection.replace(differentDirection.find("[:R*0..2]->"), 11,
                             "[:R*0..2]-");
  EXPECT_EQ(plan(differentDirection + "RETURN a,b,1.0/(w+1.0) AS weight")
                .find("SUMMARY"),
            std::string::npos);
}

TEST_F(ComputationPrefixRewriteMetadata,
       PartitionedCountSumKeepsGlobalEmptyGroupAndSum) {
  const auto stages =
      std::string("MATCH (a:Person)-[:R]->(m:Person) WITH a,COUNT(m) AS n ") +
      "MATCH (a)-[:KNOWS]->(b:Person) ";
  auto parsed = parser::Parser::parseQuery(
      "FILL SUMMARY(n) FROM (" + stages +
      "WITH a,b,SUM(n) AS value RETURN a.id,b.id,value)");
  Binder binder(context.get());
  ASSERT_NO_THROW(binder.bind(*parsed[0]));
  for (auto* entry : context->getCatalog()->getExtendedIndexEntries(
           context->getTransaction()))
    context->getCatalog()->markExtendedIndexReady(entry->getName());
  const auto text = plan(stages + "RETURN SUM(n) AS total");
  EXPECT_NE(text.find("SUMMARY"), std::string::npos) << text;
  EXPECT_NE(text.find("AGGREGATE[Group By []"), std::string::npos) << text;
  EXPECT_NE(text.find("DISTINCT["), std::string::npos) << text;
  EXPECT_EQ(text.find("-R,"), std::string::npos) << text;
  // DISTINCT is not additive across physical key partitions.
  EXPECT_EQ(plan(stages + "RETURN SUM(DISTINCT n) AS total").find("SUMMARY"),
            std::string::npos);
  // A changed first-stage measure must not inherit the COUNT proof.
  auto different = stages;
  different.replace(different.find("COUNT(m)"), 8, "SUM(m.id)");
  EXPECT_EQ(plan(different + "RETURN SUM(n) AS total").find("SUMMARY"),
            std::string::npos);
  for (auto* entry : context->getCatalog()->getExtendedIndexEntries(
           context->getTransaction()))
    entry->getAuxInfoUnsafe()
        .cast<catalog::FillIndexAuxInfo>()
        .setAggregateNumericContract(
            catalog::FillAggregateNumericContract::LEGACY_UNSPECIFIED);
  EXPECT_EQ(plan(stages + "RETURN SUM(n) AS total").find("SUMMARY"),
            std::string::npos);
}

}  // namespace
}  // namespace neug::binder
