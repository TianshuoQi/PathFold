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
#include <gtest/gtest.h>
#include <algorithm>
#include <limits>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/index/computation_prefix_enumerator.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"

namespace neug::index {
namespace {
class ComputationPrefixBinding : public ::testing::Test {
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
          property_name: score
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: creationDate
          property_type:
            temporal:
              datetime: ""
      primary_keys: [id]
  edge_types:
    - type_name: KNOWS
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: Person, destination_vertex: Person, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
    Carrier vertex;
    vertex.sourceLabels = {"Person"};
    vertex.uniqueKey = vertex.coversAllKeys = vertex.preservesNull = vertex.preservesGroupPresence = true;
    auto pair = vertex;
    pair.kind = CarrierKind::DerivedEdge;
    pair.destinationLabels = {"Person"};
    pair.relationshipType = "SUMMARY_PAIR";
    carriers = {vertex, pair};
    limits.prefixes = true;
  }
  EnumerationResult enumerate(const std::string& query, const Constraints& proof = {}) {
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    auto bound = binder.bindForIndexEnumeration(*parsed[0]);
    return enumerateComputationPrefixes(query, *bound, carriers, limits, {}, "query", proof);
  }
  void rebind(const std::string& query) {
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0])) << query;
  }
  void replay(const EnumerationResult& result) {
    for (const auto& candidate : result.candidates) {
      rebind(candidate.toCypher());
      for (const auto& use : result.uses) {
        if (use.definitions[0] != candidate.definitionKey)
          continue;
        auto text = candidate.toCypher();
        const auto position = text.rfind("\nRETURN ");
        ASSERT_NE(position, std::string::npos);
        text.replace(position + 1, 6, "WITH");
        rebind(text + "\n" + use.residualQuery);
      }
    }
  }
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
  std::vector<Carrier> carriers;
  Limits limits;
};

TEST_F(ComputationPrefixBinding, OptionalNullKeysAndGlobalEmptyGroupsAreRejected) {
  EXPECT_TRUE(enumerate("MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) RETURN q, count(p)").candidates.empty());
  EXPECT_TRUE(enumerate("MATCH (p:Person) RETURN count(p)").candidates.empty());
  auto valid = enumerate("MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) RETURN p, count(q)");
  ASSERT_FALSE(valid.candidates.empty());
  replay(valid);
}

TEST_F(ComputationPrefixBinding, CollectListOutputsAndNonInjectiveKeysAreRejected) {
  for (const auto& query : {
           "MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p, collect(q.id) AS qs RETURN p, qs[0]",
           "MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p.id % 2, count(q)",
           "MATCH (p:Person)-[r:KNOWS]->(q:Person) RETURN p, r, count(q)"})
    EXPECT_TRUE(enumerate(query).candidates.empty()) << query;
}

TEST_F(ComputationPrefixBinding, GraphAliasesAndTransportNameCollisionsRoundTrip) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p AS value_0, count(q) AS n WITH value_0 AS __iv_key_0, n + 1 AS score RETURN __iv_key_0.id, score");
  ASSERT_GE(result.candidates.size(), 2u);
  replay(result);
}

TEST_F(ComputationPrefixBinding, QuotedEndpointSeedAndRetainedKeysRoundTrip) {
  const auto result = enumerate(
      "MATCH (`left key`:Person)-[:KNOWS]->(`right``key`:Person) "
      "WITH DISTINCT `left key`,`right``key` "
      "OPTIONAL MATCH(`left key`)-[:KNOWS]->(w:Person) "
      "WITH `left key`,`right``key`,COUNT(w) AS n "
      "WITH `left key`,`right``key`,n+1 AS score "
      "RETURN `left key`,`right``key`,score");
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(std::any_of(result.uses.begin(), result.uses.end(), [](const auto& use) {
    return use.replacedThroughPart == 3;
  }));
  replay(result);
}

TEST_F(ComputationPrefixBinding, ExplicitAliasContainingBackticksIsNotDecodedTwice) {
  const auto result = enumerate(
      "MATCH(p:Person)-[:KNOWS]->(q:Person) "
      "WITH p AS ```quoted```,COUNT(q) AS n "
      "WITH ```quoted```,n+1 AS score RETURN ```quoted```,score");
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, InitiallyQuotedKeyContainingBackticksRoundTrips) {
  const auto result = enumerate(
      "MATCH(`left``key`:Person)-[:KNOWS]->(q:Person) "
      "RETURN `left``key`,COUNT(q) AS n");
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, BoundaryOrderLimitAndFilterRemainOnline) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p, count(q) AS n WHERE n > 1 RETURN p.id, n ORDER BY n DESC, p.id LIMIT 3");
  ASSERT_FALSE(result.candidates.empty());
  bool hasFilter = false, hasOrder = false;
  for (const auto& use : result.uses) {
    hasFilter |= use.residualQuery.find("WHERE n > 1") != std::string::npos;
    hasOrder |= use.residualQuery.find("ORDER BY") != std::string::npos && use.residualQuery.find("LIMIT 3") != std::string::npos;
  }
  EXPECT_TRUE(hasFilter);
  EXPECT_TRUE(hasOrder);
  replay(result);
}

TEST_F(ComputationPrefixBinding, HiddenOrderAggregateCannotBeLost) {
  // The binder itself rejects this unsupported hidden aggregation before any
  // candidate can claim an incomplete projection interface.
  EXPECT_ANY_THROW(enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p.id, count(q) ORDER BY sum(q.score)"));
}

TEST_F(ComputationPrefixBinding, DistinctCannotRegainADroppedGroupingKey) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p, count(q) AS n WITH DISTINCT n RETURN n");
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& use : result.uses)
    EXPECT_EQ(use.replacedThroughPart, 0u);
  replay(result);
}

TEST_F(ComputationPrefixBinding, LiteralClauseWordsDoNotCreateProjectionBoundaries) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) /* WITH RETURN */ WITH p, count(q) AS n RETURN p, CASE WHEN n > 0 THEN 'WITH RETURN' ELSE 'ORDER' END AS text // WITH\n");
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, SpecializedFixedVertexCanRemainASecondOutputKey) {
  const auto fixed = "MATCH (tag:Person) WHERE tag.id = CAST('42','INT64') MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(tag) WITH tag, p, count(*) AS n RETURN p.id, n";
  auto result = enumerate(fixed);
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(std::any_of(result.candidates.begin(), result.candidates.end(),
                         [](const auto& c) { return c.keys.size() == 2; }));
  replay(result);
  auto shared = enumerate("MATCH (tag:Person) WHERE tag.id = $id MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(tag) RETURN p, count(*)");
  ASSERT_FALSE(shared.candidates.empty());
  for (const auto& candidate : shared.candidates) {
    EXPECT_EQ(candidate.keys.size(), 2u);
    EXPECT_EQ(candidate.toCypher().find("$id"), std::string::npos);
  }
  replay(shared);
}

TEST_F(ComputationPrefixBinding, ParameterSelectorBecomesAReusableGroupingDimension) {
  for (const auto& query : {
           "MATCH (selector:Person {id:$id})<-[:KNOWS]-(p:Person) OPTIONAL MATCH (p)-[r:KNOWS]->(q:Person) RETURN p.id, count(DISTINCT r) AS n ORDER BY n DESC, p.id LIMIT 10",
           "MATCH (selector:Person),(p:Person) WHERE selector.id=$id OPTIONAL MATCH (p)-[r:KNOWS]->(selector) RETURN p.id, count(DISTINCT r) AS n ORDER BY p.id",
           "MATCH (selector:Person),(p:Person) WHERE (selector.id=$id AND (p.score>0 AND p.score<100)) OPTIONAL MATCH (p)-[r:KNOWS]->(selector) RETURN p.id,count(DISTINCT r) AS n",
           "MATCH (selector:Person),(p:Person) WHERE selector.id=$id AND ((p.score>0 AND p.score<100) OR p.score=200) OPTIONAL MATCH (p)-[r:KNOWS]->(selector) RETURN p.id,count(DISTINCT r) AS n",
           "MATCH (`selector`:Person),(p:Person) WHERE ($id = `selector`.`id`) AND p.score > 0 OPTIONAL MATCH (p)-[r:KNOWS]->(`selector`) WITH p,count(DISTINCT r) AS n WHERE n > $minimum RETURN p.id,n"}) {
    auto result = enumerate(query);
    ASSERT_FALSE(result.candidates.empty()) << query;
    for (const auto& candidate : result.candidates) {
      EXPECT_EQ(candidate.keys.size(), 2u);
      EXPECT_EQ(candidate.toCypher().find("$id"), std::string::npos);
      EXPECT_EQ(candidate.toCypher().find("$minimum"), std::string::npos);
    }
    for (const auto& use : result.uses) {
      EXPECT_EQ(use.replacedThroughPart, 0u);
      EXPECT_NE(use.residualQuery.find("$id"), std::string::npos);
    }
    replay(result);
  }
}

TEST_F(ComputationPrefixBinding, ParameterMapRemovalPreservesStaticFieldsAndQuotedValues) {
  for (const auto& query : {
           "MATCH (selector:Person {id:$id,score:42})-[:KNOWS]->(p:Person) RETURN p,count(*) AS n",
           "MATCH (selector:Person {score:42,id:$id})-[:KNOWS]->(p:Person) RETURN p,count(*) AS n",
           "MATCH (selector:Person {score:42,id:$id,creationDate:TIMESTAMP('2012-01-01')})-[:KNOWS]->(p:Person) RETURN p,count(*) AS n"}) {
    auto result = enumerate(query);
    // TIMESTAMP conversion is partial, so the last form is deliberately not
    // generalized even when this particular literal is valid.
    if (std::string(query).find("TIMESTAMP") != std::string::npos) {
      EXPECT_TRUE(result.candidates.empty());
      continue;
    }
    ASSERT_FALSE(result.candidates.empty());
    for (const auto& candidate : result.candidates) {
      EXPECT_NE(candidate.toCypher().find("score:42"), std::string::npos);
      EXPECT_EQ(candidate.toCypher().find("$id"), std::string::npos);
    }
    replay(result);
  }
}

TEST_F(ComputationPrefixBinding, ParameterGeneralizationRejectsUnprovedGrainAndEmptyGroups) {
  for (const auto& query : {
           "MATCH (selector:Person {score:$score})-[:KNOWS]->(p:Person) RETURN p,count(*)",
           "MATCH (selector:Person)-[:KNOWS]->(p:Person) WHERE selector.id=$id OR p.score=1 RETURN p,count(*)",
           "MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(selector:Person {id:$id}) RETURN p,count(selector)",
           "MATCH (selector:Person {id:$id})-[:KNOWS]->(p:Person)-[:KNOWS]->(q:Person) RETURN p,q,count(*)",
           "MATCH (selector:Person {id:$id})-[:KNOWS]->(p:Person) RETURN count(p)",
           "MATCH (selector:Person {id:$id})-[:KNOWS]->(p:Person) RETURN p,count(10 / p.score)",
           "MATCH (selector:Person {id:$id})-[:KNOWS]->(p:Person) RETURN p,sum(p.score)",
           "MATCH (selector:Person {id:$id})-[:KNOWS]->(p:Person)-[:KNOWS]->(q:Person) WHERE q.score > $minimum RETURN p,count(*)"})
    EXPECT_TRUE(enumerate(query).candidates.empty()) << query;
}

TEST_F(ComputationPrefixBinding, ParameterGeneralizationNeedsUniqueNonNullSelectorContract) {
  const auto query = "MATCH (selector:Person {score:$score})-[:KNOWS]->(p:Person) RETURN p,count(*)";
  Constraints proof;
  proof.uniqueProperties["Person"] = {"score"};
  EXPECT_TRUE(enumerate(query, proof).candidates.empty());
  proof.nonNullProperties["Person"] = {"score"};
  const auto result = enumerate(query, proof);
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, ParameterRangeOnExistingGroupKeyStaysOnline) {
  for (const auto& predicate : {"p.score > $minimum", "$minimum < p.score",
                                "p.score >= $minimum", "$minimum <= p.score",
                                "p.score <> $minimum",
                                "p.score < $minimum", "p.score <= $minimum"}) {
    const auto query = "MATCH (p:Person)-[:KNOWS]->(q:Person) WHERE " +
        std::string(predicate) + " WITH p,count(q) AS n ORDER BY n DESC,p.id LIMIT 10 RETURN p.id,n";
    const auto result = enumerate(query);
    ASSERT_FALSE(result.candidates.empty()) << query;
    for (const auto& candidate : result.candidates) {
      EXPECT_EQ(candidate.keys.size(), 1u);
      EXPECT_EQ(candidate.toCypher().find("$minimum"), std::string::npos);
    }
    for (const auto& use : result.uses) {
      EXPECT_EQ(use.replacedThroughPart, 0u);
      EXPECT_NE(use.residualQuery.find("$minimum"), std::string::npos);
      EXPECT_NE(use.residualQuery.find("ORDER BY"), std::string::npos);
    }
    replay(result);
  }
  EXPECT_TRUE(enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WHERE p.score > $minimum RETURN q,count(p)").candidates.empty());
}

TEST_F(ComputationPrefixBinding, FinalMandatoryPersonCanSummarizeNullableFriends) {
  auto result = enumerate("MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(friend:Person) WITH p, friend, count(*) AS n WITH p, friend, n + 1 AS score RETURN p, sum(score) AS friendsScore ORDER BY p.id + friendsScore DESC");
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(std::any_of(result.uses.begin(), result.uses.end(),
                         [](const auto& u) { return u.replacedThroughPart == 2; }));
  replay(result);
}

TEST_F(ComputationPrefixBinding, ParametersInsideCaseSubqueriesAndRecursionAreRejected) {
  for (const auto& query : {
           "MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p, count(CASE WHEN q.score > $minimum THEN 1 ELSE 0 END)",
           "MATCH (p:Person)-[:KNOWS]->(q:Person) WHERE EXISTS { MATCH (q)-[:KNOWS]->(x:Person) WHERE x.score > $minimum } RETURN p, count(q)",
           "MATCH (p:Person)-[:KNOWS*1..2 (r, n | WHERE n.score > $minimum)]->(q:Person) RETURN p, count(q)"})
    EXPECT_TRUE(enumerate(query).candidates.empty()) << query;
}

TEST_F(ComputationPrefixBinding, RuntimeBoundaryFilterCannotEnterLaterPrefixes) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p, count(q) AS n WHERE n > $minimum WITH p, n + 1 AS score RETURN p, score");
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& use : result.uses) {
    EXPECT_EQ(use.replacedThroughPart, 0u);
    EXPECT_NE(use.residualQuery.find("$minimum"), std::string::npos);
  }
  for (const auto& candidate : result.candidates) {
    EXPECT_EQ(candidate.toCypher().find("$minimum"), std::string::npos);
    rebind(candidate.toCypher());
  }
}

TEST_F(ComputationPrefixBinding, RepeatedAggregateOrderExpressionCanBeRestored) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p, count(q) ORDER BY count(q) DESC");
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, UnboundedWalkRequiresExplicitFiniteMatchesProof) {
  const std::string query = "MATCH (p:Person)-[:KNOWS*0..]->(q:Person) RETURN p, count(q)";
  EXPECT_TRUE(enumerate(query).candidates.empty());
  Constraints proof;
  RecursiveConstraint path;
  path.sourceLabels = path.destinationLabels = {"Person"};
  path.relationshipTypes = {"KNOWS"};
  path.lowerBound = 0;
  path.upperBound = std::numeric_limits<uint64_t>::max();
  path.finiteMatches = true;
  proof.recursivePaths = {path};
  auto result = enumerate(query, proof);
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
  EXPECT_TRUE(enumerate("MATCH (p:Person)-[:KNOWS*0..]-(q:Person) RETURN p,count(q)", proof).candidates.empty());
  proof.recursivePaths[0].lowerBound = 1;
  EXPECT_TRUE(enumerate(query, proof).candidates.empty());
}

TEST_F(ComputationPrefixBinding, NonPrimaryIdentityRequiresUniqueAndNonNullContracts) {
  const std::string query = "MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p.score, count(q)";
  EXPECT_TRUE(enumerate(query).candidates.empty());
  Constraints proof;
  proof.uniqueProperties["Person"] = {"score"};
  // A UNIQUE nullable property still merges all NULL-valued vertices in one
  // original group; adding the vertex key would split that group.
  EXPECT_TRUE(enumerate(query, proof).candidates.empty());
  proof.nonNullProperties["Person"] = {"score"};
  auto result = enumerate(query, proof);
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
  proof.uniqueProperties.clear();
  EXPECT_TRUE(enumerate(query, proof).candidates.empty());
}

TEST_F(ComputationPrefixBinding, ExistingEdgeTargetRequiresMandatoryDirectedDomain) {
  Carrier edge = carriers[1];
  edge.kind = CarrierKind::ExistingEdgeProperties;
  edge.relationshipType = "KNOWS";
  edge.coversAllKeys = false;
  carriers = {edge};
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p,q,count(*) AS n RETURN p,q,n+1 AS score");
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates)
    EXPECT_EQ(candidate.storage->kind, CarrierKind::ExistingEdgeProperties);
  replay(result);
  for (const auto& query : {
           "MATCH (p:Person),(q:Person) RETURN p,q,count(*)",
           "MATCH (p:Person)-[:KNOWS]-(q:Person) RETURN p,q,count(*)",
           "MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) RETURN p,q,count(*)",
           "MATCH (p:Person)<-[:KNOWS]-(q:Person) RETURN p,q,count(*)"})
    EXPECT_TRUE(enumerate(query).candidates.empty()) << query;
}

TEST_F(ComputationPrefixBinding, HalfOpenTemporalWindowsKeepIntervalConstructors) {
  auto result = enumerate(
      "MATCH (p:Person) WITH p,TIMESTAMP('2012-01-01') AS startDate "
      "OPTIONAL MATCH (p)-[:KNOWS]->(m:Person) WHERE startDate <= m.creationDate "
      "AND m.creationDate < startDate + INTERVAL('100 DAYS') "
      "WITH p,startDate,count(m) AS first "
      "OPTIONAL MATCH (p)-[:KNOWS]->(n:Person) WHERE startDate + INTERVAL('100 DAYS') <= n.creationDate "
      "AND n.creationDate < startDate + INTERVAL('200 DAYS') "
      "WITH p,first,count(n) AS second RETURN p.id,first,second,CASE WHEN first > second THEN first-second ELSE second-first END AS diff");
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(std::any_of(result.uses.begin(), result.uses.end(),
                         [](const auto& use) { return use.replacedThroughPart == 3; }));
  replay(result);
}

TEST_F(ComputationPrefixBinding, KeyPropertiesAreRestoredWithoutRedundantColumns) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p.id,p.score,p.creationDate,count(q) AS n");
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates)
    EXPECT_EQ(candidate.columns.size(), 1u);
  for (const auto& use : result.uses) {
    EXPECT_NE(use.residualQuery.find(".`score`"), std::string::npos);
    EXPECT_NE(use.residualQuery.find(".`creationDate`"), std::string::npos);
  }
  replay(result);
}

TEST_F(ComputationPrefixBinding, ProjectionAndOrderTextPreserveArithmeticParentheses) {
  auto result = enumerate("MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) WITH p,count(q) AS n WITH p,n,100 / (1 + n) AS score RETURN p.id,n,score ORDER BY 100 / (1 + n),p.id SKIP 1 LIMIT 2");
  ASSERT_FALSE(result.candidates.empty());
  bool finalizer = false;
  for (const auto& candidate : result.candidates)
    finalizer |= candidate.toCypher().find("100 / (1 + n)") != std::string::npos;
  EXPECT_TRUE(finalizer);
  for (const auto& use : result.uses) {
    if (use.replacedThroughPart != 2) {
      EXPECT_NE(use.residualQuery.find("100 / (1 + n)"), std::string::npos);
    }
  }
  replay(result);
}

TEST_F(ComputationPrefixBinding, TrailingLineCommentCannotSwallowGeneratedAliases) {
  auto result = enumerate("MATCH (p:Person)-[:KNOWS]->(q:Person) RETURN p,count(q) // final comment without newline");
  ASSERT_FALSE(result.candidates.empty());
  replay(result);
}

TEST_F(ComputationPrefixBinding, CountDerivedSumPartitionsTheExactMultiStageInput) {
  const std::string prefix =
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n "
      "MATCH (a:Person)-[:KNOWS]-(b:Person)-[:KNOWS]-(p) WHERE id(a) <> id(p) ";
  const auto result = enumerate(prefix + "RETURN sum(n) AS total");
  size_t partitions = 0;
  bool single = false, pair = false;
  for (const auto& candidate : result.candidates) {
    if (candidate.logicalDefinitionKey.find("COUNT_SUM_PARTITION:") != 0) continue;
    ++partitions;
    single |= candidate.keys.size() == 1;
    pair |= candidate.keys.size() == 2;
    EXPECT_EQ(candidate.toCypher().find(prefix), 0u);
    EXPECT_EQ(candidate.columns.size(), 1u);
    for (const auto& use : result.uses) {
      if (use.definitions[0] != candidate.definitionKey) continue;
      EXPECT_EQ(use.replacedThroughPart, 1u);
      EXPECT_NE(use.residualQuery.find("SUM(`value_0`)"), std::string::npos);
    }
  }
  EXPECT_EQ(partitions, 6u); // Three non-NULL vertices: three singles and pairs.
  EXPECT_TRUE(single);
  EXPECT_TRUE(pair);
  replay(result);
}

TEST_F(ComputationPrefixBinding, CountSumPartitionKeepsEarlierLimitsAndNullableKeysOnline) {
  const auto result = enumerate(
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n ORDER BY n LIMIT 3 "
      "OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) RETURN sum(n) AS total");
  size_t partitions = 0;
  for (const auto& candidate : result.candidates) {
    if (candidate.logicalDefinitionKey.find("COUNT_SUM_PARTITION:") != 0) continue;
    ++partitions;
    EXPECT_EQ(candidate.keys.size(), 1u);
    EXPECT_NE(candidate.toCypher().find("ORDER BY n LIMIT 3"), std::string::npos);
    EXPECT_NE(candidate.toCypher().find("OPTIONAL MATCH"), std::string::npos);
    EXPECT_EQ(candidate.toCypher().find("`q` AS"), std::string::npos);
  }
  EXPECT_EQ(partitions, 1u);
  replay(result);
}

TEST_F(ComputationPrefixBinding, CountSumPartitionRejectsUnprovedMeasuresAndRuntimeParameters) {
  for (const auto& query : {
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,sum(tag.score) AS n MATCH (p)-[:KNOWS]->(q:Person) RETURN sum(n) AS total",
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n MATCH (p)-[:KNOWS]->(q:Person) RETURN sum(n - 1) AS total",
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n MATCH (p)-[:KNOWS]->(q:Person) RETURN sum(DISTINCT n) AS total",
      "MATCH (p:Person)-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n MATCH (p)-[:KNOWS]->(q:Person) WHERE q.score > $threshold RETURN sum(n) AS total",
      "MATCH (p:Person {id:$id})-[:KNOWS]->(tag:Person) WITH p,count(tag) AS n MATCH (p)-[:KNOWS]->(q:Person) RETURN sum(n) AS total"}) {
    const auto result = enumerate(query);
    for (const auto& candidate : result.candidates)
      EXPECT_NE(candidate.logicalDefinitionKey.find("COUNT_SUM_PARTITION:"), 0u) << query;
    replay(result);
  }
}
}  // namespace
}  // namespace neug::index
