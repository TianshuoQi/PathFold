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
#include <set>
#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/index/bound_index_candidate_adapter.h"
#include "neug/compiler/index/computation_prefix_enumerator.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"

namespace neug::index {
namespace {
const char* schema = R"yaml(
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
          property_name: weight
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
        - property_id: 1
          property_name: score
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
)yaml";
class IndexCandidateBinding : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(schema));
    context = std::make_unique<main::ClientContext>(metadata.get());
    proof.exactArithmetic = true;
    Carrier c;
    c.sourceLabels = {"City"};
    c.uniqueKey = c.coversAllKeys = true;
    c.preservesNull = c.preservesGroupPresence = true;
    carriers = {c};
  }
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
  Constraints proof;
  std::vector<Carrier> carriers;
};
TEST_F(IndexCandidateBinding, RealCypherProducesBindableMultiColumnDefinition) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH "
       "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(*), SUM(z.score), AVG(z.score)"},
      proof, carriers, {}, true);
  for (const auto& d : result.diagnostics)
    ADD_FAILURE() << d.source << ": " << d.reason;
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].columns.size(), 3u);
  EXPECT_EQ(result.candidates[0].relationships[0].types,
            std::vector<std::string>{"HAS_RESTAURANT"});
  const auto source = result.candidates[0].toCypher();
  auto parsed = parser::Parser::parseQuery(source);
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
}
TEST_F(IndexCandidateBinding, RuntimeParameterIsNeverMaterialized) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH "
       "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE z.score > $minimum RETURN x, COUNT(*)"},
      proof, carriers);
  EXPECT_TRUE(result.candidates.empty());
  EXPECT_TRUE(result.diagnostics.empty());
}
TEST_F(IndexCandidateBinding, TypedEdgesNarrowUnlabelledFunctionalDestinations) {
  Carrier carrier;
  carrier.sourceLabels = {"Person"};
  carrier.uniqueKey = carrier.coversAllKeys = true;
  carrier.preservesNull = carrier.preservesGroupPresence = true;
  carrier.resolvesDestinationId = true;
  proof.relationships = {{{"LIVES_IN"}, false, true, false},
                        {{"HAS_RESTAURANT"}, false, true, false}};
  auto result = context->enumerateIndexCandidates(
      {"MATCH (p:Person)-[:LIVES_IN]->(c)-[:HAS_RESTAURANT]->(r) "
       "RETURN p.id,c.id,r.id"}, proof, {carrier}, {}, true);
  bool found = false;
  for (const auto& candidate : result.candidates) {
    if (candidate.kind != CandidateKind::EndpointMapping ||
        candidate.columns.size() != 2 || candidate.relationships.size() != 2)
      continue;
    found = true;
    for (const auto& node : candidate.nodes)
      EXPECT_EQ(node.labels.size(), 1u);
    auto parsed = parser::Parser::parseQuery(candidate.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  EXPECT_TRUE(found);
}
TEST_F(IndexCandidateBinding, TypedEndpointsExcludeUnrelatedRelationTables) {
  auto multiSchema = std::string(schema);
  const std::string relation =
      "- {source_vertex: Person, destination_vertex: City, relation: MANY_TO_MANY}";
  multiSchema.replace(multiSchema.find(relation), relation.size(),
      relation + "\n        - {source_vertex: Restaurant, destination_vertex: City, relation: MANY_TO_MANY}");
  metadata->updateSchema(multiSchema);
  Carrier carrier;
  carrier.sourceLabels = {"Person"};
  carrier.uniqueKey = carrier.coversAllKeys = true;
  carrier.preservesNull = carrier.preservesGroupPresence = true;
  carrier.resolvesDestinationId = true;
  proof.relationships = {{{"LIVES_IN_Person_City"}, false, true, false}};
  auto result = context->enumerateIndexCandidates(
      {"MATCH (p:Person)-[:LIVES_IN]->(c:City) RETURN p.id,c.id"},
      proof, {carrier}, {}, true);
  bool found = false;
  for (const auto& candidate : result.candidates) {
    if (candidate.kind != CandidateKind::EndpointMapping)
      continue;
    found = true;
    ASSERT_EQ(candidate.relationships.size(), 1u);
    EXPECT_EQ(candidate.relationships[0].types,
              std::vector<std::string>{"LIVES_IN_Person_City"});
    auto parsed = parser::Parser::parseQuery(candidate.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  EXPECT_TRUE(found);
}
TEST_F(IndexCandidateBinding, UniqueRuntimeKeyKeepsFullDomainDistinctSummary) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) "
       "WHERE y.id=$cityId OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x.id AS personId,COUNT(DISTINCT z) AS n"},
      proof, carriers, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  bool found = false;
  for (const auto& use : result.uses)
    for (const auto& recovery : use.recoveries)
      if (recovery.rule == "R2distinct") {
        found = true;
        EXPECT_FALSE(use.remainingFilters.empty());
      }
  EXPECT_TRUE(found);
  for (const auto& candidate : result.candidates) {
    const auto source = candidate.toCypher();
    EXPECT_EQ(source.find('$'), std::string::npos);
    auto parsed = parser::Parser::parseQuery(source);
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
}
TEST_F(IndexCandidateBinding, UniqueRestaurantOwnerProducesPartitionedDistinctRecovery) {
  proof.relationships.push_back({{"HAS_RESTAURANT"}, false, false, true});
  auto result = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) OPTIONAL MATCH "
       "(y)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN x.id,COUNT(DISTINCT z)"},
      proof, carriers, {}, true);
  bool found = false;
  for (const auto& use : result.uses)
    for (const auto& recovery : use.recoveries)
      if (recovery.rule == "R2partition") {
        found = true;
        EXPECT_EQ(recovery.deduplicateBindings.size(), 2u);
        ASSERT_TRUE(recovery.noMatchOperand);
        EXPECT_TRUE(recovery.noMatchOperand->nullable);
      }
  EXPECT_TRUE(found);
}
TEST_F(IndexCandidateBinding, OptionalParallelBoundaryAtomRetainsMandatoryInput) {
  Carrier pair;
  pair.kind = CarrierKind::DerivedEdge;
  pair.sourceLabels = {"Person"};
  pair.destinationLabels = {"City"};
  pair.uniqueKey = pair.coversAllKeys = true;
  pair.preservesNull = pair.preservesGroupPresence = true;
  Limits limits;
  limits.path = 1;
  const auto result = context->enumerateIndexCandidates(
      {"MATCH (p:Person)-[:LIVES_IN]->(c:City) "
       "OPTIONAL MATCH (p)-[r:LIVES_IN]->(c) RETURN p,c,COUNT(r)"},
      proof, {pair}, limits, true);
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates) {
    ASSERT_EQ(candidate.relationships.size(), 1u);
    auto parsed = parser::Parser::parseQuery(candidate.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  for (const auto& use : result.uses) {
    EXPECT_EQ(use.remainingRelationships, std::vector<size_t>{0});
    ASSERT_EQ(use.reads.size(), 1u);
    EXPECT_TRUE(use.reads[0].optional);
    EXPECT_EQ(use.reads[0].relationships, std::vector<size_t>{1});
  }
}
TEST_F(IndexCandidateBinding, ImpossibleOptionalEndpointDoesNotBecomeWildcard) {
  Carrier person = carriers[0];
  person.sourceLabels = {"Person"};
  const auto result = context->enumerateIndexCandidates(
      {"MATCH (p:Person) OPTIONAL MATCH (p)-[r:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN p,COUNT(r)"}, proof, {person}, {}, true);
  // HAS_RESTAURANT starts at City. An empty typed intersection must never
  // print a candidate with an untyped relationship that could match LIVES_IN.
  EXPECT_TRUE(result.candidates.empty());
}
TEST_F(IndexCandidateBinding, LiteralFilterCanMoveIntoIndex) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH "
       "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE z.score > 10 RETURN x, COUNT(*)"},
      proof, carriers);
  for (const auto& d : result.diagnostics)
    ADD_FAILURE() << d.reason;
  ASSERT_EQ(result.candidates.size(), 1u);
  ASSERT_EQ(result.candidates[0].predicates.size(), 1u);
  const auto text = result.candidates[0].toCypher();
  EXPECT_NE(text.find("10"), std::string::npos);
  auto parsed = parser::Parser::parseQuery(text);
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
}
TEST_F(IndexCandidateBinding, AliasesShareDefinitionsAcrossHistory) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH "
       "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(*)",
       "MATCH "
       "(a:Person)-[:LIVES_IN]->(b:City)-[:HAS_RESTAURANT]->(c:Restaurant) "
       "RETURN a, COUNT(*)"},
      proof, carriers);
  EXPECT_EQ(result.candidates.size(), 1u);
}
TEST_F(IndexCandidateBinding, DistinctWithoutLocalSetProofHasNoCandidate) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) OPTIONAL MATCH "
       "(y)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN x, COUNT(DISTINCT z)"},
      proof, carriers);
  EXPECT_TRUE(result.candidates.empty());
  EXPECT_TRUE(result.diagnostics.empty());
  result = context->enumerateIndexCandidates(
      {"MATCH (x:Person) UNWIND [1,2] AS n RETURN x, COUNT(n)"}, proof,
      carriers);
  EXPECT_FALSE(result.diagnostics.empty());
  EXPECT_THROW(context->enumerateIndexCandidates(
                   {"CREATE NODE TABLE Forbidden(id INT64, PRIMARY KEY(id))"},
                   proof, carriers),
               std::invalid_argument);
}
TEST_F(IndexCandidateBinding, WithInputIsRetainedInsteadOfRecomputed) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) WITH x,y "
       "MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN x, COUNT(*)"},
      proof, carriers, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  bool secondPart = false;
  for (const auto& use : result.uses)
    if (use.source.ends_with("/1"))
      secondPart = true;
  EXPECT_TRUE(secondPart);
}
TEST_F(IndexCandidateBinding, WeightedExpressionsUseBoundDependencies) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH "
       "(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(x.weight), SUM(z.score*x.weight)"},
      proof, carriers, {}, true);
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  bool weightedCount = false, weightedSum = false;
  for (const auto& use : result.uses)
    for (const auto& rec : use.recoveries) {
      weightedCount |= rec.rule == "R2c";
      weightedSum |= rec.rule == "R3c";
    }
  EXPECT_TRUE(weightedCount);
  EXPECT_TRUE(weightedSum);
}
TEST_F(IndexCandidateBinding, RecursiveMappingUsesExplicitManyToOneProof) {
  RecursiveConstraint mapping;
  mapping.sourceLabels = {"Person"};
  mapping.relationshipTypes = {"LIVES_IN"};
  mapping.destinationLabels = {"City"};
  mapping.lowerBound = 1;
  mapping.upperBound = 3;
  mapping.finiteMatches = mapping.uniqueSource = mapping.uniqueDestination =
      mapping.uniquePath = true;
  proof.recursivePaths = {mapping};
  Carrier carrier;
  carrier.sourceLabels = {"Person"};
  carrier.uniqueKey = carrier.coversAllKeys = carrier.resolvesDestinationId =
      true;
  carrier.preservesNull = carrier.preservesGroupPresence = true;
  const std::string query =
      "MATCH (x:Person)-[:LIVES_IN*1..3]->(y:City) RETURN x,y";
  auto result = context->enumerateIndexCandidates({query}, proof, {carrier});
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::EndpointMapping);
  auto parsed = parser::Parser::parseQuery(result.candidates[0].toCypher());
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  proof.recursivePaths[0].uniqueSource = false;
  EXPECT_EQ(context->enumerateIndexCandidates({query}, proof, {carrier})
                .candidates.size(),
            1u);
  proof.recursivePaths[0].uniquePath = false;
  EXPECT_TRUE(context->enumerateIndexCandidates({query}, proof, {carrier})
                  .candidates.empty());
}
TEST_F(IndexCandidateBinding, CompleteAverageAndDistinctUseTheirOwnContracts) {
  const std::string pattern =
      "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) ";
  auto result = context->enumerateIndexCandidates(
      {pattern + "RETURN y, AVG(z.score)"}, {}, carriers);
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::CompleteAggregate);
  result = context->enumerateIndexCandidates({pattern + "RETURN DISTINCT y"},
                                             {}, carriers);
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::Existence);
}
TEST_F(IndexCandidateBinding, RowProjectionUsesDeclaredDirectionalCardinality) {
  Carrier person;
  person.sourceLabels = {"Person"};
  person.uniqueKey = person.coversAllKeys = true;
  person.preservesNull = person.preservesGroupPresence = true;
  const std::string query =
      "MATCH (x:Person)-[:LIVES_IN]->(y:City) RETURN x, y.id";
  EXPECT_TRUE(context->enumerateIndexCandidates({query}, {}, {person})
                  .candidates.empty());
  proof.relationships = {{{"LIVES_IN"}, true, true, false}};
  auto result = context->enumerateIndexCandidates({query}, proof, {person});
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::Projection);
  auto parsed = parser::Parser::parseQuery(result.candidates[0].toCypher());
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
}
TEST_F(IndexCandidateBinding, UpstreamScalarAliasRemainsAnExternalInput) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) WITH x.weight AS w, y "
       "MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN y, SUM(w)"},
      proof, carriers, {}, true);
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  ASSERT_EQ(result.candidates[0].columns.size(), 1u);
  EXPECT_EQ(result.candidates[0].columns[0].kind, ColumnKind::CountRows);
}
TEST_F(IndexCandidateBinding, CarriedGraphNamesAreFrozenAtEachWithBoundary) {
  auto parsed = parser::Parser::parseQuery(
      "MATCH(y:City) WITH y AS first WITH first AS second "
      "MATCH(second)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WITH second AS last,COUNT(z) AS n RETURN last.id,n");
  binder::Binder binder(context.get());
  auto bound = binder.bindForIndexEnumeration(*parsed[0]);
  auto parts = extractQueryParts(*bound, proof);
  ASSERT_EQ(parts.size(), 4u);
  const auto identity = parts[0].outputs[0].binding;
  EXPECT_EQ(parts[1].bindingNames.at(identity), "first");
  EXPECT_EQ(parts[2].bindingNames.at(identity), "second");
  EXPECT_EQ(parts[3].bindingNames.at(identity), "last");
}
TEST_F(IndexCandidateBinding, ReintroducedSpellingDoesNotCaptureCarriedIdentity) {
  auto parsed = parser::Parser::parseQuery(
      "MATCH(y:City) WITH y AS a MATCH(y:City) WITH a AS b,y AS c "
      "MATCH(b)-[:HAS_RESTAURANT]->(r:Restaurant) "
      "RETURN b.id AS firstId,c.id AS secondId,COUNT(r)");
  binder::Binder binder(context.get());
  auto bound = binder.bindForIndexEnumeration(*parsed[0]);
  auto parts = extractQueryParts(*bound, proof);
  ASSERT_EQ(parts.size(), 3u);
  const auto first = parts[0].outputs[0].binding;
  const auto second = parts[1].outputs[1].binding;
  EXPECT_NE(first, second);
  EXPECT_EQ(parts[1].bindingNames.at(first), "a");
  EXPECT_EQ(parts[1].bindingNames.at(second), "y");
  EXPECT_EQ(parts[2].bindingNames.at(first), "b");
  EXPECT_EQ(parts[2].bindingNames.at(second), "c");
}
TEST_F(IndexCandidateBinding, TypedTemporalLiteralCanBeRebound) {
  const auto internal = Expression::literal("2026-01-01", "DATE32");
  EXPECT_THROW(internal.toCypher(), std::invalid_argument);
  const auto literal = Expression::literal("2026-01-01", "DATE");
  auto parsed = parser::Parser::parseQuery("RETURN " + literal.toCypher());
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
}
TEST_F(IndexCandidateBinding, CaseAndNullColumnsRoundTripThroughBinding) {
  proof.relationships = {{{"HAS_RESTAURANT"}, true, true, false}};
  auto result = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN y, CASE WHEN z.score > 0 THEN z.score ELSE NULL END"},
      proof, carriers);
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates) {
    const auto text = candidate.toCypher();
    SCOPED_TRACE(text);
    auto parsed = parser::Parser::parseQuery(text);
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
}
TEST_F(IndexCandidateBinding, LiteralFingerprintPreservesFloatingPrecision) {
  auto parsed = parser::Parser::parseQuery(
      "MATCH (y:City) RETURN y, 1.000000001 AS first, 1.000000002 AS second");
  binder::Binder binder(context.get());
  auto bound = binder.bindForIndexEnumeration(*parsed[0]);
  auto parts = extractQueryParts(*bound, proof);
  ASSERT_EQ(parts.size(), 1u);
  ASSERT_EQ(parts[0].outputs.size(), 3u);
  EXPECT_NE(parts[0].outputs[1].structuralKey(),
            parts[0].outputs[2].structuralKey());
}

TEST_F(IndexCandidateBinding, OptionalCountsRetainNullExtension) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) "
       "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(*), COUNT(z), COUNT(z.score), "
       "COUNT(CASE WHEN z.score IS NULL THEN 0 ELSE z.score END)"},
      proof, carriers, Limits{3, 4}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& use : r.uses) {
    ASSERT_EQ(use.reads.size(), 1u);
    EXPECT_TRUE(use.reads[0].optional);
    ASSERT_EQ(use.recoveries.size(), 4u);
    EXPECT_EQ(use.recoveries[0].noMatchOperand->name, "1");
    EXPECT_TRUE(use.recoveries[1].noMatchOperand->nullable);
    EXPECT_EQ(use.recoveries[3].noMatchOperand->name, "CASE");
  }
}
TEST_F(IndexCandidateBinding, OptionalOuterParameterStaysOnTheMatchBoundary) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) "
       "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE x.weight > $minimum RETURN x,COUNT(z)"},
      proof, carriers, {}, true);
  EXPECT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  ASSERT_FALSE(r.uses.empty());
  for (const auto& candidate : r.candidates)
    EXPECT_EQ(candidate.toCypher().find('$'), std::string::npos);
  for (const auto& use : r.uses) {
    EXPECT_TRUE(use.remainingFilters.empty());
    ASSERT_EQ(use.reads.size(), 1u);
    EXPECT_TRUE(use.reads[0].optional);
    ASSERT_EQ(use.reads[0].matchPredicates.size(), 1u);
    EXPECT_NE(use.reads[0].matchPredicates[0].toCypher().find("minimum"),
              std::string::npos);
  }
}
TEST_F(IndexCandidateBinding, OptionalInternalParameterCannotBeSummarized) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) "
       "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE z.score > $minimum RETURN x,COUNT(z)"},
      proof, carriers);
  EXPECT_TRUE(r.candidates.empty());
}
TEST_F(IndexCandidateBinding, OptionalAverageHasSeparateMissingOperand) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City) OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN y,AVG(CASE WHEN z.score IS NULL THEN 7 ELSE z.score END)"},
      proof, carriers, {}, true);
  ASSERT_FALSE(r.candidates.empty());
  EXPECT_EQ(r.candidates[0].columns.size(), 2u);
  EXPECT_EQ(r.uses[0].recoveries[0].rule, "R4a");
  EXPECT_EQ(r.uses[0].recoveries[0].noMatchOperand->name, "CASE");
}
TEST_F(IndexCandidateBinding, OptionalBoundariesSurviveWith) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City) OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WITH y,COUNT(z) AS firstCount "
       "OPTIONAL MATCH (x:Person)-[:LIVES_IN]->(y) "
       "RETURN y,firstCount,COUNT(x)"},
      proof, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_EQ(r.candidates.size(), 2u);
  bool first = false, second = false;
  for (const auto& u : r.uses) {
    first |= u.source.ends_with("/0");
    second |= u.source.ends_with("/1");
    EXPECT_TRUE(u.reads[0].optional);
  }
  EXPECT_TRUE(first && second);
}
TEST_F(IndexCandidateBinding, OptionalDependentBranchRetainsItsBinding) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person) OPTIONAL MATCH (x)-[:LIVES_IN]->(y:City) "
       "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN "
       "x,COUNT(*)"},
      proof, {carriers[0]}, {}, true);
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates)
    EXPECT_EQ(c.relationships[0].types,
              std::vector<std::string>{"HAS_RESTAURANT"});
}
TEST_F(IndexCandidateBinding, PartialFinalizerStaysAfterAggregateRecovery) {
  proof.exactArithmetic = false;
  auto result = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN y, 100 / (1 + COUNT(*)) AS score ORDER BY score"},
      proof, carriers, {}, true);
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& c : result.candidates) {
    EXPECT_EQ(c.columns.size(), 1u);
    EXPECT_EQ(c.columns[0].kind, ColumnKind::CountRows);
    EXPECT_EQ(c.toCypher().find(" / "), std::string::npos);
    auto parsed = parser::Parser::parseQuery(c.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  ASSERT_FALSE(result.uses.empty());
  EXPECT_EQ(result.uses[0].recoveries.size(), 1u);
}
TEST_F(IndexCandidateBinding, PartialOperandOrFilterCannotBePrecomputed) {
  proof.exactArithmetic = false;
  for (const auto& tail : {"RETURN y, SUM(100 / z.score)",
                           "WHERE 100 / z.score > 1 RETURN y, COUNT(*)"}) {
    auto result = context->enumerateIndexCandidates(
        {std::string("MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) ") +
         tail},
        proof, carriers);
    EXPECT_TRUE(result.candidates.empty());
    EXPECT_TRUE(!result.diagnostics.empty() ||
                result.rejections.contains(
                    "partial_filter_requires_unfiltered_bag_preserving_lookup"));
  }
}
TEST_F(IndexCandidateBinding, BoundLabelRestoresGraphIdentityAndRebinds) {
  auto result = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[r]->(z) RETURN y, "
       "COUNT(CASE WHEN LABEL(z) = 'Restaurant' THEN z ELSE NULL END)"},
      proof, carriers, {}, true);
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_FALSE(result.candidates.empty());
  bool foundLabel = false;
  for (const auto& c : result.candidates) {
    auto source = c.toCypher();
    foundLabel |= source.find("LABEL(") != std::string::npos;
    auto parsed = parser::Parser::parseQuery(source);
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  EXPECT_TRUE(foundLabel);
}
TEST_F(IndexCandidateBinding, PhysicalAlternativesRetainTheirOwnCarrier) {
  Carrier first = carriers[0];
  first.kind = CarrierKind::DerivedEdge;
  first.destinationLabels = {"Restaurant"};
  first.relationshipType = "IDX_FIRST";
  auto alternative = first;
  alternative.relationshipType = "IDX_SECOND";
  auto result = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN y, z, "
       "COUNT(*)"},
      proof, {first, alternative}, {}, true);
  ASSERT_EQ(result.candidates.size(), 2u);
  EXPECT_EQ(result.candidates[0].logicalDefinitionKey,
            result.candidates[1].logicalDefinitionKey);
  EXPECT_NE(result.candidates[0].definitionKey,
            result.candidates[1].definitionKey);
  ASSERT_TRUE(result.candidates[0].storage);
  ASSERT_TRUE(result.candidates[1].storage);
  EXPECT_NE(result.candidates[0].storage->structuralKey(),
            result.candidates[1].storage->structuralKey());
  ASSERT_EQ(result.uses.size(), 2u);
  EXPECT_NE(result.uses[0].reads[0].carriers, result.uses[1].reads[0].carriers);
}
TEST_F(IndexCandidateBinding,
       ExactPrefixesPreserveAggregateAndFinalizerStages) {
  const std::string query =
      "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WITH y, COUNT(DISTINCT z) AS n "
      "WITH y, 100 / (1 + n) AS score RETURN y.id, score";
  auto parsed = parser::Parser::parseQuery(query);
  binder::Binder binder(context.get());
  auto bound = binder.bindForIndexEnumeration(*parsed[0]);
  Limits limits;
  limits.prefixes = true;
  auto result = enumerateComputationPrefixes(query, *bound, carriers, limits);
  ASSERT_FALSE(result.candidates.empty());
  bool hasFinalizer = false;
  for (const auto& c : result.candidates) {
    EXPECT_EQ(c.kind, CandidateKind::Computation);
    hasFinalizer |= c.toCypher().find("100 / (1 + n)") != std::string::npos;
    auto generated = parser::Parser::parseQuery(c.toCypher());
    neug::binder::Binder check(context.get());
    EXPECT_NO_THROW(check.bindForIndexEnumeration(*generated[0]))
        << c.toCypher();
  }
  EXPECT_TRUE(hasFinalizer);
  for (const auto& use : result.uses)
    EXPECT_EQ(use.scope, "prefix");
}
TEST_F(IndexCandidateBinding, ExactPrefixRequiresInjectiveGraphKeys) {
  Limits limits;
  limits.prefixes = true;
  for (const auto& query : {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
                            "RETURN y.id % 2, COUNT(z)",
                            "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
                            "WHERE z.score > $minimum RETURN y, COUNT(z)"}) {
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    auto bound = binder.bindForIndexEnumeration(*parsed[0]);
    EXPECT_TRUE(enumerateComputationPrefixes(query, *bound, carriers, limits)
                    .candidates.empty());
  }
}

TEST_F(IndexCandidateBinding, GroupTopKBoundKeepsExactOriginalRanking) {
  Carrier person = carriers[0];
  person.sourceLabels = {"Person"};
  Limits limits;
  limits.prefixes = true;
  const std::string query =
      "MATCH (p:Person)-[:LIVES_IN]->(c:City)-[:HAS_RESTAURANT]->(r:Restaurant) "
      "WHERE p.weight>$minimum WITH c,p,COUNT(r) AS n "
      "ORDER BY n DESC,p.id,c.id LIMIT 2 WITH DISTINCT p RETURN p.id";
  const auto result = context->enumerateIndexCandidates({query}, proof, {person}, limits, true);
  bool found = false;
  for (const auto& candidate : result.candidates) {
    if (!candidate.logicalDefinitionKey.starts_with("GROUP_TOPK_BOUND:"))
      continue;
    found = true;
    EXPECT_EQ(candidate.keys.size(), 1u);
    EXPECT_NE(candidate.toCypher().find("MAX("), std::string::npos);
    EXPECT_EQ(candidate.toCypher().find('$'), std::string::npos);
    EXPECT_EQ(candidate.toCypher().find("WHERE"), std::string::npos);
    auto parsed = parser::Parser::parseQuery(candidate.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
    for (const auto& use : result.uses) {
      if (use.definitions == std::vector<std::string>{candidate.definitionKey}) {
        EXPECT_TRUE(use.residualQuery.ends_with(query));
      }
    }
  }
  EXPECT_TRUE(found);
  const auto incorrectTieOrder = std::string(query).replace(query.find("p.id,c.id"), 9, "c.id,p.id");
  const auto rejected = context->enumerateIndexCandidates({incorrectTieOrder}, proof, {person}, limits);
  EXPECT_TRUE(std::none_of(rejected.candidates.begin(), rejected.candidates.end(), [](const auto& candidate) {
    return candidate.logicalDefinitionKey.starts_with("GROUP_TOPK_BOUND:");
  }));
}
TEST_F(IndexCandidateBinding, GroupTopKBoundDoesNotGeneralizePartialLiteralFilteredValues) {
  Carrier person = carriers[0];
  person.sourceLabels = {"Person"};
  Limits limits;
  limits.prefixes = true;
  const std::string query =
      "MATCH (p:Person)-[:LIVES_IN]->(c:City)-[:HAS_RESTAURANT]->(r:Restaurant) "
      "WHERE p.weight>0 WITH c,p,COUNT(1/(r.score-1)) AS n "
      "ORDER BY n DESC,p.id,c.id LIMIT 2 WITH DISTINCT p RETURN p.id";
  const auto result = context->enumerateIndexCandidates({query}, proof, {person}, limits);
  EXPECT_TRUE(std::none_of(result.candidates.begin(), result.candidates.end(), [](const auto& candidate) {
    return candidate.logicalDefinitionKey.starts_with("GROUP_TOPK_BOUND:");
  }));
}
TEST_F(IndexCandidateBinding, PublicApiEnablesExactPrefixesAndUses) {
  const std::string query =
      "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WITH y, COUNT(DISTINCT z) AS n "
      "WITH y, 100 / (1 + n) AS score RETURN y.id, score";
  auto local = context->enumerateIndexCandidates({query}, proof, carriers);
  EXPECT_TRUE(std::none_of(
      local.candidates.begin(), local.candidates.end(),
      [](const auto& c) { return c.kind == CandidateKind::Computation; }));
  Limits limits;
  limits.prefixes = true;
  auto result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  ASSERT_FALSE(result.truncated);
  EXPECT_TRUE(std::any_of(
      result.candidates.begin(), result.candidates.end(), [](const auto& c) {
        return c.kind == CandidateKind::Computation &&
               c.toCypher().find("100 / (1 + n)") != std::string::npos;
      }));
  std::set<std::string> definitions;
  for (const auto& c : result.candidates)
    EXPECT_TRUE(definitions.insert(c.definitionKey).second);
  bool prefixUse = false, localUse = false;
  for (const auto& use : result.uses) {
    prefixUse |= use.scope == "prefix";
    localUse |= use.scope == "local";
    if (use.scope == "prefix") {
      EXPECT_FALSE(use.residualQuery.empty());
      EXPECT_EQ(use.definitions.size(), 1u);
    }
    for (const auto& key : use.definitions)
      EXPECT_TRUE(definitions.contains(key));
  }
  EXPECT_TRUE(prefixUse);
  EXPECT_TRUE(localUse);
  auto hidden = context->enumerateIndexCandidates({query}, proof, carriers,
                                                  limits, false);
  EXPECT_TRUE(hidden.uses.empty());
  std::set<std::string> hiddenDefinitions;
  for (const auto& c : hidden.candidates) {
    EXPECT_TRUE(c.storage);
    hiddenDefinitions.insert(c.definitionKey);
  }
  EXPECT_EQ(definitions, hiddenDefinitions);
  EXPECT_EQ(result.generated, hidden.generated);
  EXPECT_EQ(result.combinations, hidden.combinations);
}
TEST_F(IndexCandidateBinding, PublicPrefixBudgetsShareTheLocalWorkAllowance) {
  const std::string query =
      "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WITH y, COUNT(z) AS n RETURN y, n + 1 AS score";
  Limits unlimited;
  unlimited.maxGenerated = unlimited.maxCombinations = 0;
  auto local = context->enumerateIndexCandidates({query}, proof, carriers,
                                                 unlimited, true);
  ASSERT_FALSE(local.truncated);
  ASSERT_GT(local.generated, 0u);
  ASSERT_GT(local.combinations, 0u);
  auto isPrefix = [](const auto& c) {
    return c.kind == CandidateKind::Computation;
  };
  auto limits = unlimited;
  limits.prefixes = true;
  limits.maxGenerated = local.generated;
  auto result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  EXPECT_TRUE(result.truncated);
  EXPECT_LE(result.generated, limits.maxGenerated);
  EXPECT_TRUE(std::none_of(result.candidates.begin(), result.candidates.end(),
                           isPrefix));
  limits.maxGenerated = local.generated + 1;
  result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  EXPECT_TRUE(result.truncated);
  EXPECT_EQ(result.generated, limits.maxGenerated);
  EXPECT_TRUE(std::any_of(result.candidates.begin(), result.candidates.end(),
                          isPrefix));
  limits.maxGenerated = 0;
  limits.maxCombinations = local.combinations;
  result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  EXPECT_TRUE(result.truncated);
  EXPECT_LE(result.combinations, limits.maxCombinations);
  EXPECT_TRUE(std::none_of(result.candidates.begin(), result.candidates.end(),
                           isPrefix));
  limits.maxCombinations = local.combinations + 1;
  result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  EXPECT_TRUE(result.truncated);
  EXPECT_LE(result.combinations, limits.maxCombinations);
  EXPECT_EQ(std::count_if(result.candidates.begin(), result.candidates.end(),
                          isPrefix),
            1);
  limits.maxCombinations = 0;
  result =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  EXPECT_FALSE(result.truncated);
  EXPECT_GT(result.generated, local.generated);
  EXPECT_GT(result.combinations, local.combinations);
}
TEST_F(IndexCandidateBinding,
       PublicPrefixHistoryDeduplicatesPhysicalDefinitions) {
  const std::string query =
      "MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "WITH y, COUNT(z) AS n RETURN y, n + 1 AS score";
  Limits limits;
  limits.prefixes = true;
  const auto single =
      context->enumerateIndexCandidates({query}, proof, carriers, limits, true);
  const auto repeated = context->enumerateIndexCandidates(
      {query, query}, proof, carriers, limits, true);
  ASSERT_FALSE(repeated.truncated);
  EXPECT_EQ(repeated.candidates.size(), single.candidates.size());
  std::set<std::string> sources;
  for (const auto& use : repeated.uses)
    if (use.scope == "prefix")
      sources.insert(use.source.substr(0, use.source.find('/')));
  EXPECT_EQ(sources, (std::set<std::string>{"query0", "query1"}));
  EXPECT_EQ(repeated.generated, 2 * single.generated);
  EXPECT_EQ(repeated.combinations, 2 * single.combinations);
}
TEST_F(IndexCandidateBinding,
       UpstreamCarrierDomainsFollowRetainedGraphIdentities) {
  auto extract = [&](const std::string& query) {
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    auto bound = binder.bindForIndexEnumeration(*parsed[0]);
    return extractQueryParts(*bound, proof);
  };
  auto parts = extract(
      "MATCH (p:Person)-[:LIVES_IN]->(c:City) "
      "WITH p AS resident, c AS city WITH resident, city "
      "MATCH (city)-[:HAS_RESTAURANT]->(z:Restaurant) "
      "RETURN resident, city, COUNT(z)");
  ASSERT_GE(parts.size(), 3u);
  ASSERT_EQ(parts.back().carrierDomains.size(), 1u);
  const auto& domain = parts.back().carrierDomains[0];
  EXPECT_TRUE(domain.directed);
  EXPECT_EQ(domain.types, (std::vector<std::string>{"LIVES_IN"}));
  EXPECT_TRUE(parts.back().inputBindings.contains(domain.source));
  EXPECT_TRUE(parts.back().inputBindings.contains(domain.destination));
  parts = extract(
      "MATCH (p:Person) OPTIONAL MATCH (p)-[:LIVES_IN]->(c:City) "
      "WITH p,c MATCH (c)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN "
      "p,c,COUNT(z)");
  EXPECT_TRUE(parts.back().carrierDomains.empty());
  parts = extract(
      "MATCH (p:Person)-[:LIVES_IN]->(c:City) WITH c "
      "MATCH (c)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN c,COUNT(z)");
  EXPECT_TRUE(parts.back().carrierDomains.empty());
  parts = extract(
      "MATCH (p:Person)-[:LIVES_IN]-(c:City) WITH p,c "
      "MATCH (c)-[:HAS_RESTAURANT]->(z:Restaurant) RETURN p,c,COUNT(z)");
  EXPECT_TRUE(parts.back().carrierDomains.empty());
}
TEST_F(IndexCandidateBinding,
       PublicPrefixReceivesUniqueNonNullPropertyContracts) {
  const std::string query = "MATCH (p:Person) RETURN p.weight, COUNT(*) AS n";
  Carrier person = carriers[0];
  person.sourceLabels = {"Person"};
  Limits limits;
  limits.prefixes = true;
  auto isPrefix = [](const auto& c) {
    return c.kind == CandidateKind::Computation;
  };
  for (int contracts = 0; contracts < 4; ++contracts) {
    Constraints declared;
    if (contracts & 1)
      declared.uniqueProperties["Person"].insert("weight");
    if (contracts & 2)
      declared.nonNullProperties["Person"].insert("weight");
    const auto result = context->enumerateIndexCandidates(
        {query}, declared, {person}, limits, true);
    const auto found = std::any_of(result.candidates.begin(),
                                   result.candidates.end(), isPrefix);
    EXPECT_EQ(found, contracts == 3) << "contracts=" << contracts;
  }
}
TEST_F(IndexCandidateBinding, RecursiveMappingUsesExplicitOneToOneProof) {
  RecursiveConstraint mapping;
  mapping.sourceLabels = {"Person"};
  mapping.relationshipTypes = {"LIVES_IN"};
  mapping.destinationLabels = {"City"};
  mapping.lowerBound = 1;
  mapping.upperBound = 3;
  mapping.finiteMatches = mapping.uniqueSource = mapping.uniqueDestination =
      mapping.uniquePath = true;
  proof.recursivePaths = {mapping};
  Carrier carrier;
  carrier.sourceLabels = {"Person"};
  carrier.uniqueKey = carrier.coversAllKeys = carrier.resolvesDestinationId =
      true;
  carrier.preservesNull = carrier.preservesGroupPresence = true;
  const std::string query =
      "MATCH (x:Person)-[:LIVES_IN*1..3]->(y:City) RETURN x,y";
  auto result = context->enumerateIndexCandidates({query}, proof, {carrier});
  ASSERT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::EndpointMapping);
  auto parsed = parser::Parser::parseQuery(result.candidates[0].toCypher());
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  proof.recursivePaths[0].uniqueSource = false;
  // The local many-to-one extension only needs one directional proof.
  // Remove both before expecting no vertex mapping.
  proof.recursivePaths[0].uniqueDestination = false;
  EXPECT_TRUE(context->enumerateIndexCandidates({query}, proof, {carrier})
                  .candidates.empty());
}

TEST_F(IndexCandidateBinding, OptionalOuterPredicateRemainsOnline) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City) "
       "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE x.weight > $minimum RETURN x,COUNT(z)"},
      proof, carriers, {}, true);
  EXPECT_TRUE(r.diagnostics.empty());
  for (const auto& candidate : r.candidates)
    EXPECT_EQ(candidate.toCypher().find("$minimum"), std::string::npos);
}

TEST_F(IndexCandidateBinding, SameKeyDistinctAggregateRoundTrips) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN y, COUNT(DISTINCT z.score), SUM(DISTINCT z.score), AVG(DISTINCT z.score)"},
      {}, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  auto found = std::find_if(r.candidates.begin(), r.candidates.end(),
      [](const auto& candidate) {
        return candidate.kind == CandidateKind::Aggregate &&
               candidate.columns.size() == 3;
      });
  ASSERT_NE(found, r.candidates.end());
  const auto& c = *found;
  ASSERT_EQ(c.columns.size(), 3u);
  for (const auto& col : c.columns)
    EXPECT_TRUE(col.distinct || col.kind == ColumnKind::CountDistinctNonNull);
  auto parsed = parser::Parser::parseQuery(c.toCypher());
  binder::Binder binder(context.get());
  EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  EXPECT_NE(c.toCypher().find("COUNT(DISTINCT"), std::string::npos);
}

TEST_F(IndexCandidateBinding, OnlineArithmeticDoesNotRequireExactMaterialization) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(*) + 1 AS score ORDER BY score DESC LIMIT 10"},
      {}, carriers);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates)
    EXPECT_EQ(c.toCypher().find(" + "), std::string::npos);
}

TEST_F(IndexCandidateBinding, MinMaxMergeWithoutArithmeticAssertion) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, MIN(z.score), MAX(z.score)"},
      {}, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  ASSERT_EQ(r.uses[0].recoveries.size(), 2u);
  EXPECT_EQ(r.uses[0].recoveries[0].rule, "R9min");
  EXPECT_EQ(r.uses[0].recoveries[1].rule, "R9max");
}

TEST_F(IndexCandidateBinding, DistinctExistenceKeepsOperandIdentity) {
  Carrier pair = carriers[0];
  pair.kind = CarrierKind::DerivedEdge;
  pair.destinationLabels = {"Restaurant"};
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(DISTINCT z)"},
      {}, {pair}, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates) {
    EXPECT_EQ(c.kind, CandidateKind::Existence);
    EXPECT_EQ(c.keys.size(), 2u);
    EXPECT_TRUE(c.columns.empty());
  }
  r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN x, COUNT(DISTINCT z), COUNT(*)"}, {}, {pair});
  EXPECT_TRUE(r.candidates.empty());
}


TEST_F(IndexCandidateBinding, OptionalDistinctOnlyWhenGroupingFixesEveryKey) {
  const std::string prefix = "MATCH (x:Person)-[:LIVES_IN]->(y:City) "
      "OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) ";
  auto r = context->enumerateIndexCandidates(
      {prefix + "RETURN x,y,COUNT(DISTINCT z)"}, {}, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  ASSERT_EQ(r.uses[0].recoveries.size(), 1u);
  EXPECT_EQ(r.uses[0].recoveries[0].rule, "R2distinct");
  EXPECT_TRUE(r.uses[0].recoveries[0].noMatchOperand->nullable);
  r = context->enumerateIndexCandidates(
      {prefix + "RETURN x,COUNT(DISTINCT z)"}, {}, carriers);
  EXPECT_TRUE(r.candidates.empty());
}


TEST_F(IndexCandidateBinding, TypedCorrelatedPatternExistenceCanRemainOrMove) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE NOT (x)-[:LIVES_IN]->(y) RETURN x,COUNT(*)"},
      {}, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& use : r.uses) {
    ASSERT_EQ(use.remainingFilters.size(), 1u);
    EXPECT_EQ(use.remainingFilters[0].name, "NOT");
    ASSERT_EQ(use.remainingFilters[0].children.size(), 1u);
    EXPECT_EQ(use.remainingFilters[0].children[0].kind, ExpressionKind::PatternExists);
    EXPECT_EQ(use.remainingFilters[0].children[0].children.size(), 3u);
  }
  // Hiding y requires absorbing the complete parameter-free predicate.
  Carrier root = carriers[0]; root.sourceLabels = {"Person"};
  r = context->enumerateIndexCandidates(
      {"MATCH (x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE NOT (x)-[:LIVES_IN]->(y) RETURN x,COUNT(*)"}, {}, {root});
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& candidate : r.candidates) {
    EXPECT_NE(candidate.toCypher().find("EXISTS { MATCH"), std::string::npos);
    const auto parsed = parser::Parser::parseQuery(candidate.toCypher());
    binder::Binder rebound(context.get());
    EXPECT_NO_THROW(rebound.bindForIndexEnumeration(*parsed[0]));
  }
}

TEST_F(IndexCandidateBinding, ListMembershipAndLabelsCanBeRebound) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE z.score IN [1,2] RETURN y,COUNT(z)"}, {}, carriers);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates) {
    auto parsed = parser::Parser::parseQuery(c.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
  auto parsed = parser::Parser::parseQuery("MATCH (n:Person:City) RETURN label(n)");
  binder::Binder binder(context.get());
  auto bound = binder.bindForIndexEnumeration(*parsed[0]);
  auto parts = extractQueryParts(*bound, {});
  ASSERT_TRUE(parts[0].unsupportedReason.empty());
  ASSERT_EQ(parts[0].outputs[0].name, "LABEL");
  EXPECT_EQ(parts[0].outputs[0].children.size(), 1u);
}


TEST_F(IndexCandidateBinding, WideningCastsAreTotalButParsingCastsAreNot) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "RETURN y,COUNT(CAST(z.score,'DOUBLE'))"}, {}, carriers);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates) {
    auto parsed = parser::Parser::parseQuery(c.toCypher());
    binder::Binder binder(context.get());
    EXPECT_NO_THROW(binder.bindForIndexEnumeration(*parsed[0]));
  }
}

TEST_F(IndexCandidateBinding, OptionalEndpointPredicateIsPreservedOnRead) {
  auto r = context->enumerateIndexCandidates(
      {"MATCH (y:City) OPTIONAL MATCH (y)-[:HAS_RESTAURANT]->(z:Restaurant) "
       "WHERE y.id>$minimum RETURN y,COUNT(z)"}, {}, carriers, {}, true);
  ASSERT_TRUE(r.diagnostics.empty());
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& use : r.uses) {
    EXPECT_TRUE(use.reads[0].optional);
    ASSERT_EQ(use.reads[0].matchPredicates.size(), 1u);
    EXPECT_TRUE(use.remainingFilters.empty());
  }
}
}  // namespace
}  // namespace neug::index
