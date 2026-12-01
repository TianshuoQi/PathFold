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
#include "neug/compiler/index/index_candidate_enumerator.h"
#include <gtest/gtest.h>
#include <algorithm>

namespace neug::index {
namespace {
using E = Expression;
QueryPart chain() {
  QueryPart q;
  q.source = "q";
  q.nodes = {{"x", {"X"}}, {"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"r", 0, 1, {"R"}}, {"s", 1, 2, {"S"}}};
  q.groupBy = {E::variable("x")};
  q.aggregates = {E::aggregate("COUNT")};
  q.outputs = {E::variable("x"), q.aggregates[0]};
  return q;
}
void aggregates(QueryPart& q, std::vector<Expression> agg) {
  q.aggregates = std::move(agg);
  q.outputs = q.groupBy;
  q.outputs.insert(q.outputs.end(), q.aggregates.begin(), q.aggregates.end());
}
Carrier point(std::string type) {
  Carrier c;
  c.sourceLabels = {std::move(type)};
  c.coversAllKeys = c.uniqueKey = c.resolvesDestinationId = true;
  c.preservesNull = c.preservesGroupPresence = true;
  return c;
}
Carrier edge(std::string from, std::string to) {
  auto c = point(std::move(from));
  c.kind = CarrierKind::DerivedEdge;
  c.destinationLabels = {std::move(to)};
  return c;
}
Constraints exact() {
  Constraints c;
  c.exactArithmetic = true;
  return c;
}
size_t countKind(const EnumerationResult& r, CandidateKind kind) {
  return std::count_if(r.candidates.begin(), r.candidates.end(),
                       [&](const auto& c) { return c.kind == kind; });
}
bool hasRule(const EnumerationResult& r, const std::string& rule) {
  for (const auto& u : r.uses)
    for (const auto& rec : u.recoveries)
      if (rec.rule == rule)
        return true;
  return false;
}
TEST(IndexCandidateEnumerator, MultiColumnAggregateAndNullableAverage) {
  auto q = chain();
  auto score = E::property("z", "score");
  aggregates(q, {E::aggregate("COUNT"), E::aggregate("SUM", {score}),
                 E::aggregate("AVG", {score}, "DOUBLE")});
  auto r = enumerateCandidates({q}, exact(), {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns.size(), 3u);
  EXPECT_TRUE(hasRule(r, "R2a"));
  EXPECT_TRUE(hasRule(r, "R3a"));
  EXPECT_TRUE(hasRule(r, "R4a"));
  auto text = r.candidates[0].toCypher();
  EXPECT_NE(text.find("COUNT(*)"), std::string::npos);
  EXPECT_NE(text.find("COUNT(`n1`.`score`)"), std::string::npos);
  Limits l;
  l.columns = 2;
  EXPECT_TRUE(
      enumerateCandidates({q}, exact(), {point("Y")}, l).candidates.empty());
}
TEST(IndexCandidateEnumerator, AverageSharesWidenedIntegerSumColumn) {
  auto q = chain();
  auto score = E::property("z", "score", "INT32");
  aggregates(q, {E::aggregate("COUNT"), E::aggregate("SUM", {score}, "INT64"),
                 E::aggregate("AVG", {score}, "DOUBLE")});
  auto r = enumerateCandidates({q}, exact(), {point("Y")});
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns.size(), 3u);
}
TEST(IndexCandidateEnumerator, CountExampleHasSixValidPathKeys) {
  auto r =
      enumerateCandidates({chain()}, {},
                          {point("X"), point("Y"), point("Z"), edge("X", "Y"),
                           edge("Y", "Z"), edge("X", "Z")});
  EXPECT_EQ(countKind(r, CandidateKind::Aggregate), 6u);
}
TEST(IndexCandidateEnumerator, UpstreamBindingCannotBeDiscarded) {
  auto q = chain();
  q.inputBindings = {"z"};
  q.singletonEmptyInput = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, ParameterFilterRequiresRetainedProperty) {
  auto q = chain();
  q.predicates = {E::call(
      ">", {E::property("z", "score"), E::parameter("threshold")}, "BOOL")};
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
  auto r = enumerateCandidates({q}, {}, {edge("Y", "Z")});
  ASSERT_FALSE(r.candidates.empty());
  for (const auto& c : r.candidates)
    EXPECT_TRUE(c.predicates.empty());
}
TEST(IndexCandidateEnumerator, FixedFilterSubsetsKeepOrIntact) {
  auto q = chain();
  auto kind = E::property("z", "kind", "STRING");
  auto disjunction =
      E::call("OR",
              {E::call("=", {kind, E::literal("A", "STRING")}, "BOOL"),
               E::call("=", {kind, E::literal("B", "STRING")}, "BOOL")},
              "BOOL");
  q.predicates = {E::call(
      "AND",
      {E::call(">", {E::property("z", "score"), E::literal("10")}, "BOOL"),
       disjunction},
      "BOOL")};
  auto r = enumerateCandidates({q}, {}, {edge("Y", "Z")});
  ASSERT_EQ(countKind(r, CandidateKind::Aggregate), 4u);
  size_t withOr = 0;
  for (const auto& c : r.candidates)
    for (const auto& p : c.predicates) {
      if (p.name == "OR") {
        ++withOr;
        EXPECT_EQ(p.children.size(), 2u);
      }
      EXPECT_NE(p.name, "=");
    }
  EXPECT_EQ(withOr, 2u);
}
TEST(IndexCandidateEnumerator, SafeConjunctionPrecedesRejectedFilterSubsets) {
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT")});
  for (size_t i = 0; i < 6; ++i)
    q.predicates.push_back(E::call(">", {E::property("z", "score"),
                                       E::literal(std::to_string(i))}, "BOOL"));
  Limits limits;
  limits.maxGenerated = 30;
  limits.complete = false;
  auto result = enumerateCandidates({q}, {}, {point("Y")}, limits);
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(result.truncated);
  EXPECT_LE(result.generated, 30u);
  for (const auto& candidate : result.candidates)
    EXPECT_EQ(candidate.predicates.size(), 6u);
}
TEST(IndexCandidateEnumerator, PredicateSubsetLimitIsExplicitAndCanBeDisabled) {
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT")});
  for (size_t i = 0; i < 3; ++i)
    q.predicates.push_back(E::call(">", {E::property("z", "score"),
                                       E::literal(std::to_string(i))}, "BOOL"));
  Limits limits;
  limits.predicateSubsets = 2;
  limits.complete = false;
  auto bounded = enumerateCandidates({q}, {}, {edge("Y", "Z")}, limits);
  ASSERT_FALSE(bounded.candidates.empty());
  EXPECT_TRUE(bounded.truncated);
  EXPECT_GT(bounded.pruned["predicate_subset_limit"], 0u);
  for (const auto& candidate : bounded.candidates)
    EXPECT_TRUE(candidate.predicates.empty() || candidate.predicates.size() == 3);
  limits.predicateSubsets = 0;
  auto exhaustive = enumerateCandidates({q}, {}, {edge("Y", "Z")}, limits);
  EXPECT_FALSE(exhaustive.truncated);
  EXPECT_GT(exhaustive.candidates.size(), bounded.candidates.size());
}
TEST(IndexCandidateEnumerator, GroupingFieldMustSurvive) {
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::property("z", "category", "STRING")};
  aggregates(q, {E::aggregate("COUNT")});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, WeightedCountAndSumUseRowCount) {
  auto q = chain();
  auto weight = E::property("x", "weight");
  aggregates(q,
             {E::aggregate("COUNT", {weight}), E::aggregate("SUM", {weight})});
  auto r = enumerateCandidates({q}, exact(), {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  ASSERT_EQ(r.candidates[0].columns.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns[0].kind, ColumnKind::CountRows);
  EXPECT_TRUE(hasRule(r, "R2c"));
  EXPECT_TRUE(hasRule(r, "R3b"));
}
TEST(IndexCandidateEnumerator, SeparableProductDoesNotInventAdditionRule) {
  auto q = chain();
  auto a = E::property("z", "score"), b = E::property("x", "weight");
  aggregates(q, {E::aggregate("SUM", {E::call("*", {a, b})})});
  auto r = enumerateCandidates({q}, exact(), {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_TRUE(hasRule(r, "R3c"));
  aggregates(q, {E::aggregate("SUM", {E::call("+", {a, b})})});
  EXPECT_TRUE(
      enumerateCandidates({q}, exact(), {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, SumRequiresDeclaredExactArithmetic) {
  auto q = chain();
  aggregates(q, {E::aggregate("SUM", {E::property("z", "score")})});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
  aggregates(q, {E::aggregate("SUM", {E::property("z", "score", "DOUBLE")},
                              "DOUBLE")});
  EXPECT_TRUE(
      enumerateCandidates({q}, exact(), {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, CompleteAverageDoesNotRequireRegrouping) {
  QueryPart q;
  q.source = "avg";
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("AVG", {E::property("z", "score", "DOUBLE")},
                              "DOUBLE")});
  auto r = enumerateCandidates({q}, {}, {point("Y")});
  EXPECT_EQ(countKind(r, CandidateKind::CompleteAggregate), 1u);
  q.singletonEmptyInput = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator,
     ProjectionNeedsMatchUniquenessAndSupportsSeveralColumns) {
  auto carrier = point("Y");
  carrier.resolvesDestinationId = false;  // Exercise scalar R1, not identity recovery.
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.outputs = {E::variable("y"), E::property("z", "score"),
               E::property("z", "name", "STRING")};
  Constraints proof;
  proof.relationships = {{{"S"}, true, false, false}};
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("Y")}).candidates.empty());
  proof.relationships[0].atMostOneOutgoing = true;
  auto r = enumerateCandidates({q}, proof, {carrier});
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns.size(), 2u);
  EXPECT_EQ(r.candidates[0].kind, CandidateKind::Projection);
}
TEST(IndexCandidateEnumerator,
     RelationshipUnionContractAppliesOnlyToContainedTypes) {
  auto carrier = point("Y");
  carrier.resolvesDestinationId = false;
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.outputs = {E::variable("y"), E::property("z", "score")};
  Constraints proof;
  proof.relationships = {{{"S", "OTHER"}, false, true, false}};
  EXPECT_EQ(enumerateCandidates({q}, proof, {carrier}).candidates.size(), 1u);
  q.relationships[0].types = {"S", "UNPROVEN"};
  EXPECT_TRUE(enumerateCandidates({q}, proof, {carrier}).candidates.empty());
  proof.relationships = {{{"S"}, false, true, false},
                        {{"UNPROVEN"}, false, true, false}};
  EXPECT_TRUE(enumerateCandidates({q}, proof, {carrier}).candidates.empty());
}
TEST(IndexCandidateEnumerator,
     CollectionValuesCannotBecomeScalarPropertyColumns) {
  auto carrier = point("Y");
  carrier.resolvesDestinationId = false;
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.outputs = {E::variable("y"), E::property("z", "values", "INT64[]")};
  Constraints proof;
  proof.relationships = {{{"S"}, true, true, false}};
  EXPECT_TRUE(enumerateCandidates({q}, proof, {carrier}).candidates.empty());
  q.outputs[1] = E::call("LENGTH", {q.outputs[1]}, "INT64");
  EXPECT_EQ(enumerateCandidates({q}, proof, {carrier}).candidates.size(),
            1u);
}
TEST(IndexCandidateEnumerator, DistinctEndpointsPermitExistenceIndex) {
  auto q = chain();
  q.groupBy.clear();
  q.aggregates.clear();
  q.outputs = {E::variable("x"), E::variable("z")};
  EXPECT_TRUE(
      enumerateCandidates({q}, {}, {edge("X", "Z")}).candidates.empty());
  q.distinct = true;
  EXPECT_EQ(countKind(enumerateCandidates({q}, {}, {edge("X", "Z")}),
                      CandidateKind::Existence),
            1u);
}
TEST(IndexCandidateEnumerator, R7CountsIndependentRegions) {
  auto q = chain();
  Limits l;
  l.views = 2;
  auto r = enumerateCandidates({q}, {}, {edge("X", "Y"), point("Y")}, l, true);
  EXPECT_TRUE(hasRule(r, "R7"));
  l.views = 1;
  EXPECT_FALSE(hasRule(
      enumerateCandidates({q}, {}, {edge("X", "Y"), point("Y")}, l, true),
      "R7"));
}
TEST(IndexCandidateEnumerator, SameDataEdgeCannotBeReusedAcrossSummaries) {
  auto q = chain();
  q.nodes[2].labels = {"X"};
  q.relationships[1].types = {"R"};
  q.relationships[1].source = 2;
  q.relationships[1].destination = 1;
  q.groupBy.clear();
  aggregates(q, {E::aggregate("COUNT")});
  Limits l;
  l.views = 2;
  auto r = enumerateCandidates({q}, {}, {point("Y")}, l, true);
  EXPECT_FALSE(hasRule(r, "R7"));
  q.relationships[1].matchGroup = 1;
  EXPECT_TRUE(
      hasRule(enumerateCandidates({q}, {}, {point("Y")}, l, true), "R7"));
}

QueryPart sameTypeChain(bool directed = true) {
  auto q = chain();
  for (auto& node : q.nodes)
    node.labels = {"P"};
  for (auto& rel : q.relationships) {
    rel.types = {"R"};
    rel.directed = directed;
  }
  q.groupBy.clear();
  q.aggregates.clear();
  q.outputs = {E::property("x", "id"), E::property("y", "id"),
               E::property("z", "id")};
  return q;
}
Expression compareIds(std::string op, std::string left, std::string right,
                      std::string type = "INT64") {
  return E::call(std::move(op),
                 {E::property(std::move(left), "id", type),
                  E::property(std::move(right), "id", type)},
                 "BOOL");
}
EnumerationResult enumerateSameTypeChain(QueryPart q) {
  Limits limits;
  limits.path = 1;
  limits.views = 2;
  Constraints constraints;
  constraints.relationships = {{{"R"}, true}};
  return enumerateCandidates({q}, constraints, {edge("P", "P")}, limits, true);
}
bool hasJointRead(const EnumerationResult& result) {
  return std::any_of(result.uses.begin(), result.uses.end(),
                     [](const auto& use) { return use.reads.size() > 1 && use.edgeIdentityPredicates.empty(); });
}
TEST(IndexCandidateEnumerator, PredicateProvesDistinctDirectedEdges) {
  auto q = sameTypeChain();
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  // Nullable properties are safe: a TRUE strict comparison also establishes
  // non-NULL values; UNKNOWN must never be treated as TRUE.
  q.predicates = {compareIds("<", "x", "y"), compareIds("<", "y", "z")};
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {compareIds("<>", "x", "y")};
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {E::call("NOT", {compareIds("=", "x", "y")}, "BOOL")};
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
}
TEST(IndexCandidateEnumerator, UndirectedEdgesNeedBothOrientationsExcluded) {
  auto q = sameTypeChain(false);
  // Undirected projection multiplicity has a separate uniqueness restriction;
  // DISTINCT endpoint existence is a supported carrier for this proof test.
  q.distinct = true;
  q.predicates = {compareIds("<", "x", "y")};
  // x != y excludes equal orientation but does not exclude x == z: one
  // undirected data edge can still be traversed forward then backward.
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates.push_back(compareIds("<", "y", "z"));
  // Transitivity excludes x == z as well.
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {compareIds("<>", "x", "z")};
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
  q.relationships[0].directed = true;
  q.predicates = {compareIds("<", "x", "y")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
}
TEST(IndexCandidateEnumerator, EveryDisjunctionBranchMustExcludeEdgeReuse) {
  auto q = sameTypeChain();
  q.predicates = {E::call(
      "OR", {compareIds("<", "x", "y"), compareIds(">", "x", "y")}, "BOOL")};
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {E::call(
      "OR", {compareIds("<", "x", "y"), E::literal("true", "BOOL")}, "BOOL")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
}
TEST(IndexCandidateEnumerator, ComparisonProofKeepsTypesAndPropertyIdentity) {
  auto q = sameTypeChain();
  q.predicates = {compareIds("<>", "x", "y", "DOUBLE")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {
      E::call("<", {E::property("x", "age"), E::property("y", "id")}, "BOOL")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {E::call(
      "<>", {E::property("x", "id", "INT64"), E::property("y", "id", "STRING")},
      "BOOL")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  q.predicates = {compareIds("<=", "x", "y")};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
}
TEST(IndexCandidateEnumerator, ClausePredicatesAreNotGlobalEdgeIdentityFacts) {
  auto q = sameTypeChain();
  MatchClause first;
  first.position = 0;
  first.nodes = {0, 1, 2};
  first.relationships = {0, 1};
  first.introduced = {"x", "y", "z", "r", "s"};
  MatchClause later;
  later.position = 1;
  later.boundBefore = first.introduced;
  later.optional = true;
  later.predicates = {compareIds("<", "x", "y")};
  q.clauses = {first, later};
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  // Even an unscoped predicate is not imported into this clause when explicit
  // clause boundaries are available.
  q.predicates = later.predicates;
  EXPECT_FALSE(hasJointRead(enumerateSameTypeChain(q)));
  q.clauses[0].predicates = later.predicates;
  q.clauses.pop_back();
  EXPECT_TRUE(hasJointRead(enumerateSameTypeChain(q)));
}
TEST(IndexCandidateEnumerator, RecursiveInternalEdgesKeepReuseProtection) {
  auto q = sameTypeChain();
  q.relationships[0].recursive = true;
  q.relationships[0].upperBound = 3;
  q.predicates = {compareIds("<", "x", "y"), compareIds("<", "y", "z")};
  Constraints constraints;
  constraints.relationships = {{{"R"}, true}};
  RecursiveConstraint recursive;
  recursive.sourceLabels = recursive.destinationLabels = {"P"};
  recursive.relationshipTypes = {"R"};
  recursive.upperBound = 3;
  recursive.finiteMatches = recursive.uniqueDestination = recursive.uniquePath =
      true;
  constraints.recursivePaths.push_back(recursive);
  Limits limits;
  limits.path = 1;
  limits.views = 2;
  const auto run = [&] {
    return enumerateCandidates({q}, constraints, {edge("P", "P")}, limits,
                               true);
  };
  // Distinct path endpoints do not prove that a path's internal edges differ
  // from another region's relationship.
  auto result = run();
  EXPECT_FALSE(hasJointRead(result));
  EXPECT_GT(result.rejections["edge_reuse_not_excluded"], 0u);
  // A different MATCH legitimately permits edge reuse, and the other R8
  // contracts above suffice to generate the same two-read alternative.
  q.relationships[1].matchGroup = 1;
  EXPECT_TRUE(hasJointRead(run()));
}
QueryPart recursiveQuery() {
  QueryPart q;
  q.source = "recursive";
  q.nodes = {{"x", {"X"}}, {"z", {"Z"}}};
  Relationship r{"r", 0, 1, {"R"}};
  r.recursive = true;
  r.upperBound = UINT64_MAX;
  q.relationships = {r};
  q.outputs = {E::variable("x"), E::variable("z")};
  return q;
}
Constraints recursiveProof() {
  Constraints c;
  RecursiveConstraint r;
  r.sourceLabels = {"X"};
  r.relationshipTypes = {"R"};
  r.destinationLabels = {"Z"};
  r.finiteMatches = r.uniqueDestination = r.uniqueSource = r.uniquePath = true;
  c.recursivePaths = {r};
  return c;
}
TEST(IndexCandidateEnumerator, R8AllowsManyToOneAndPreservesBounds) {
  auto q = recursiveQuery();
  auto proof = recursiveProof();
  auto r = enumerateCandidates({q}, proof, {point("X")});
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].kind, CandidateKind::EndpointMapping);
  ASSERT_EQ(r.candidates[0].columns.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns[0].kind, ColumnKind::DestinationId);
  EXPECT_NE(r.candidates[0].toCypher().find("*1..]"), std::string::npos);
  proof.recursivePaths[0].uniqueSource = false;
  EXPECT_EQ(enumerateCandidates({q}, proof, {point("X")}).candidates.size(),
            1u);
  proof = recursiveProof();
  proof.recursivePaths[0].uniqueDestination = false;
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("X")}).candidates.empty());
  proof = recursiveProof();
  proof.recursivePaths[0].upperBound = 5;
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("X")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, RuntimeBoundOriginExcludesOnlyItsRelationship) {
  auto q = recursiveQuery();
  q.relationships[0].lowerBound = 3;
  q.relationships[0].upperBound = 5;
  auto proof = recursiveProof();
  proof.recursivePaths[0].lowerBound = 3;
  proof.recursivePaths[0].upperBound = 5;
  Limits limits;
  limits.runtimeBoundRelationships = {"another_relationship"};
  auto fixed = enumerateCandidates({q}, proof, {point("X")}, limits);
  ASSERT_EQ(fixed.candidates.size(), 1u);
  EXPECT_NE(fixed.candidates[0].toCypher().find("*3..5]"), std::string::npos);
  limits.runtimeBoundRelationships = {"r"};
  auto dynamic = enumerateCandidates({q}, proof, {point("X")}, limits);
  EXPECT_TRUE(dynamic.candidates.empty());
  EXPECT_GT(dynamic.pruned["runtime_parameter_path_bound"], 0u);
  q.groupBy = {E::variable("x")};
  aggregates(q, {E::aggregate("COUNT")});
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("X")}, limits).candidates.empty());
}
TEST(IndexCandidateEnumerator, R8EndpointUniquenessDoesNotImplyPathUniqueness) {
  auto q = recursiveQuery();
  auto proof = recursiveProof();
  proof.recursivePaths[0].uniquePath = false;
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("X")}).candidates.empty());
  q.distinct = true;
  EXPECT_EQ(enumerateCandidates({q}, proof, {point("X")}).candidates.size(),
            1u);
  q.outputs.push_back(E::property("r", "length"));
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("X")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, R8RespectsMandatoryColumnBudget) {
  Limits l;
  l.columns = 0;
  EXPECT_TRUE(
      enumerateCandidates({recursiveQuery()}, recursiveProof(), {point("X")}, l)
          .candidates.empty());
  EXPECT_EQ(enumerateCandidates({recursiveQuery()}, recursiveProof(),
                                {edge("X", "Z")}, l)
                .candidates.size(),
            1u);
}
TEST(IndexCandidateEnumerator, CarrierCoverageAndPresenceAreRequired) {
  auto q = chain();
  auto c = point("Y");
  c.coversAllKeys = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {c}).candidates.empty());
  c = point("Y");
  c.preservesGroupPresence = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {c}).candidates.empty());
  c = edge("Y", "Z");
  c.kind = CarrierKind::ExistingEdgeProperties;
  c.coversAllKeys = false;
  c.relationshipType = "OTHER";
  EXPECT_TRUE(enumerateCandidates({q}, {}, {c}).candidates.empty());
  c.relationshipType = "S";
  EXPECT_FALSE(enumerateCandidates({q}, {}, {c}).candidates.empty());
}
Expression renamed(Expression e) {
  if (!e.binding.empty())
    e.binding = "renamed_" + e.binding;
  for (auto& child : e.children)
    child = renamed(child);
  return e;
}
TEST(IndexCandidateEnumerator, AlphaEquivalentQueriesShareDefinitions) {
  auto a = chain(), b = a;
  b.source = "other";
  for (auto& n : b.nodes)
    n.binding = "renamed_" + n.binding;
  for (auto& e : b.relationships)
    e.binding = "renamed_" + e.binding;
  for (auto* expressions : {&b.groupBy, &b.aggregates, &b.outputs})
    for (auto& e : *expressions)
      e = renamed(e);
  auto r = enumerateCandidates({a, b}, {}, {point("Y")}, {}, true);
  EXPECT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.uses.size(), 2u);
}
TEST(IndexCandidateEnumerator, ReorderedTypedGraphsShareDefinitionsAndReadBindings) {
  auto a = chain(), b = a;
  b.source = "reordered";
  // The middle node is first and the two edge declarations are reversed;
  // this is neither the original array order nor its simultaneous reversal.
  b.nodes = {a.nodes[1], a.nodes[2], a.nodes[0]};
  b.relationships = {a.relationships[1], a.relationships[0]};
  const std::vector<size_t> oldToNew{2, 0, 1};
  for (auto& rel : b.relationships) {
    rel.source = oldToNew[rel.source];
    rel.destination = oldToNew[rel.destination];
  }
  const auto result = enumerateCandidates({a, b}, {}, {point("Y")}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  ASSERT_EQ(result.uses.size(), 2u);
  ASSERT_EQ(result.uses[0].reads.size(), 1u);
  EXPECT_EQ(result.uses[0].definitions, result.uses[1].definitions);
  EXPECT_EQ(result.uses[0].reads[0].bindings, result.uses[1].reads[0].bindings);
}

TEST(IndexCandidateEnumerator, OnePhysicalBagDefinitionServesThreeDisjointRegions) {
  QueryPart q;
  q.source = "symmetric";
  q.nodes = {{"p2", {"Person"}}, {"city2", {"City"}}, {"country", {"Country"}},
      {"city1", {"City"}}, {"p1", {"Person"}}, {"p3", {"Person"}}, {"city3", {"City"}}};
  q.relationships = {{"located2", 0, 1, {"located"}}, {"part2", 1, 2, {"part"}},
      {"part1", 3, 2, {"part"}}, {"located1", 4, 3, {"located"}},
      {"located3", 5, 6, {"located"}}, {"part3", 6, 2, {"part"}}};
  q.forbidEdgeReuse = false;
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 2;
  limits.views = 3; // Three independent source reads, not three storage objects.
  limits.local = limits.maxGenerated = limits.maxCombinations = 0;
  const auto result = enumerateCandidates({q}, {}, {edge("Person", "Country")}, limits, true);
  ASSERT_FALSE(result.truncated);
  bool shared = false;
  for (const auto& use : result.uses) {
    if (use.reads.size() != 3 || !use.remainingRelationships.empty()) continue;
    const std::set<std::string> physical(use.definitions.begin(), use.definitions.end());
    if (physical.size() != 1) continue;
    std::set<size_t> covered;
    for (const auto& read : use.reads) {
      ASSERT_EQ(read.relationships.size(), 2u);
      for (const auto atom : read.relationships) EXPECT_TRUE(covered.insert(atom).second);
    }
    EXPECT_EQ(covered.size(), 6u);
    shared = true;
  }
  EXPECT_TRUE(shared);
}

TEST(IndexCandidateEnumerator, GraphNormalizationPreservesDirectionKeysAndParallelAtoms) {
  auto forward = chain(), reverse = forward, parallel = forward;
  reverse.source = "reverse";
  std::swap(reverse.relationships[1].source, reverse.relationships[1].destination);
  parallel.source = "parallel";
  parallel.forbidEdgeReuse = false;
  parallel.relationships.push_back({"again", 1, 2, {"S"}});
  auto base = enumerateCandidates({forward}, {}, {point("Y")});
  auto backwards = enumerateCandidates({reverse}, {}, {point("Y")});
  auto doubled = enumerateCandidates({parallel}, {}, {point("Y")});
  ASSERT_FALSE(base.candidates.empty());
  for (const auto& candidate : base.candidates) {
    for (const auto& other : backwards.candidates)
      EXPECT_NE(candidate.definitionKey, other.definitionKey);
    for (const auto& other : doubled.candidates) {
      if (other.relationships.size() == 2) {
        EXPECT_NE(candidate.definitionKey, other.definitionKey);
      }
    }
  }
}

TEST(IndexCandidateEnumerator, CanonicalLabelingLimitReportsIncompleteSharing) {
  QueryPart q;
  q.nodes = {{"root", {"Root"}}, {"a", {"Leaf"}}, {"b", {"Leaf"}}};
  q.relationships = {{"first", 0, 1, {"R"}}, {"second", 0, 2, {"R"}}};
  q.forbidEdgeReuse = false;
  q.groupBy = {E::variable("root")};
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 2;
  limits.canonicalPermutations = 1;
  auto bounded = enumerateCandidates({q}, {}, {point("Root")}, limits, true);
  EXPECT_TRUE(bounded.truncated);
  EXPECT_GT(bounded.pruned["definition_canonicalization_symmetry_limit"], 0u);
  limits.canonicalPermutations = 0;
  const auto complete = enumerateCandidates({q}, {}, {point("Root")}, limits, true);
  EXPECT_FALSE(complete.truncated);
  EXPECT_FALSE(complete.candidates.empty());
}
TEST(IndexCandidateEnumerator,
     UnsafeExpressionsAndDistinctAggregatesAreNotInvented) {
  auto q = chain();
  auto g = E::aggregate("COUNT");
  g.distinct = true;
  aggregates(q, {g});
  auto r = enumerateCandidates({q}, {}, {point("Y")});
  EXPECT_TRUE(r.candidates.empty());
  EXPECT_FALSE(r.diagnostics.empty());
  q = chain();
  auto random = E::call("RANDOM", {});
  random.deterministic = false;
  q.outputs.push_back(random);
  EXPECT_FALSE(enumerateCandidates({q}, {}, {point("Y")}).diagnostics.empty());
  q = chain();
  aggregates(
      q, {E::aggregate(
             "SUM", {E::call("/", {E::literal("1"), E::property("z", "score")},
                             "INT64", false)})});
  EXPECT_TRUE(
      enumerateCandidates({q}, exact(), {point("Y")}).candidates.empty());
}

TEST(IndexCandidateEnumerator, PartialFilterKeepsExactRecursiveLookupOnline) {
  auto q = recursiveQuery();
  auto partial = E::call("+", {E::property("x", "score"),
                               E::parameter("delta")}, "INT64", false);
  q.predicates = {E::call(">", {partial, E::literal("2")}, "BOOL")};
  auto result = enumerateCandidates({q}, recursiveProof(), {point("X")}, {}, true);
  EXPECT_TRUE(result.diagnostics.empty());
  ASSERT_FALSE(result.uses.empty());
  for (const auto& use : result.uses) {
    ASSERT_EQ(use.remainingFilters.size(), 1u);
    EXPECT_EQ(use.remainingFilters[0].structuralKey(), q.predicates[0].structuralKey());
    EXPECT_TRUE(use.recoveries.empty());
  }
  for (const auto& candidate : result.candidates) {
    EXPECT_TRUE(candidate.predicates.empty());
    EXPECT_EQ(candidate.toCypher().find('$'), std::string::npos);
  }
  // A second total predicate must also stay online: pushing it down could
  // remove an input on which the partial predicate would fail.
  q.predicates.push_back(E::call("=", {E::property("x", "score"), E::literal("7")}, "BOOL"));
  result = enumerateCandidates({q}, recursiveProof(), {point("X")}, {}, true);
  ASSERT_FALSE(result.uses.empty());
  for (const auto& candidate : result.candidates)
    EXPECT_TRUE(candidate.predicates.empty());
  q.predicates[0].deterministic = false;
  EXPECT_FALSE(enumerateCandidates({q}, recursiveProof(), {point("X")}).diagnostics.empty());
}
TEST(IndexCandidateEnumerator,
     StringNullIsNotSqlNullAndLiteralEscapingIsStable) {
  auto string = E::literal("NULL", "STRING"), null = string;
  null.nullable = true;
  EXPECT_NE(string.structuralKey(), null.structuralKey());
  EXPECT_EQ(string.toCypher(), "'NULL'");
  EXPECT_EQ(null.toCypher(), "CAST(NULL, 'STRING')");
  EXPECT_EQ(E::literal("a'b\\c", "STRING").toCypher(), "'a\\'b\\\\c'");
}
TEST(IndexCandidateEnumerator, BudgetsFlagIncompleteResults) {
  Limits l;
  l.maxGenerated = 1;
  auto r = enumerateCandidates({chain()}, {}, {point("Y")}, l);
  EXPECT_TRUE(r.truncated);
  EXPECT_LE(r.generated, 1u);
  l = {};
  l.maxCombinations = 1;
  r = enumerateCandidates({chain()}, {}, {point("Y")}, l);
  EXPECT_TRUE(r.truncated);
  EXPECT_LE(r.combinations, 1u);
  l = {};
  l.path = 0;
  EXPECT_THROW(enumerateCandidates({chain()}, {}, {point("Y")}, l),
               std::invalid_argument);
}

QueryPart optionalChain() {
  auto q = chain();
  MatchClause first;
  first.nodes = {0, 1};
  first.relationships = {0};
  first.introduced = {"x", "y", "r"};
  MatchClause second;
  second.position = 1;
  second.optional = true;
  second.nodes = {1, 2};
  second.relationships = {1};
  second.boundBefore = first.introduced;
  second.introduced = {"z", "s"};
  q.relationships[1].matchGroup = 1;
  q.clauses = {first, second};
  return q;
}
TEST(IndexCandidateEnumerator, OptionalCountStarAndCountNodeShareOneColumn) {
  auto q = optionalChain();
  aggregates(
      q, {E::aggregate("COUNT"), E::aggregate("COUNT", {E::variable("z")})});
  Limits limits;
  limits.columns = 1;
  auto r = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].columns.size(), 1u);
  auto& recipes = r.uses[0].recoveries;
  ASSERT_EQ(recipes.size(), 2u);
  EXPECT_EQ(recipes[0].noMatchOperand->name, "1");
  EXPECT_TRUE(recipes[1].noMatchOperand->nullable);
  EXPECT_EQ(recipes[0].reads, std::vector<size_t>{0});
}
TEST(IndexCandidateEnumerator, OptionalCoalesceCountsThePaddedRow) {
  auto q = optionalChain();
  auto e = E::call("COALESCE", {E::property("z", "score"), E::literal("0")});
  aggregates(q, {E::aggregate("COUNT", {e})});
  auto r = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  const auto& missing = *r.uses[0].recoveries[0].noMatchOperand;
  ASSERT_EQ(missing.name, "COALESCE");
  ASSERT_EQ(missing.children.size(), 2u);
  EXPECT_TRUE(missing.children[0].nullable);
  EXPECT_FALSE(missing.children[1].nullable);
  EXPECT_EQ(missing.children[1].name, "0");
}
TEST(IndexCandidateEnumerator, LiteralOptionalIndicatorSumHasFilteredCount) {
  auto q = optionalChain();
  const auto condition = E::call("AND", {
      E::call("IS NOT NULL", {E::variable("z")}, "BOOL"),
      E::call("<", {E::property("z", "score"), E::literal("12")}, "BOOL")}, "BOOL");
  auto indicator = E::call("CASE", {condition, E::literal("1"), E::literal("0")});
  aggregates(q, {E::aggregate("SUM", {indicator})});
  const auto result = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  const auto& candidate = result.candidates[0];
  ASSERT_EQ(candidate.columns.size(), 1u);
  EXPECT_EQ(candidate.columns[0].kind, ColumnKind::CountRows);
  ASSERT_EQ(candidate.predicates.size(), 1u);
  EXPECT_EQ(candidate.predicates[0].name, "<");
  ASSERT_TRUE(hasRule(result, "R3a"));
  ASSERT_TRUE(result.uses[0].recoveries[0].noMatchOperand);
  EXPECT_EQ(result.uses[0].recoveries[0].noMatchOperand->name, "0");
  // A runtime date/threshold cannot be baked into a reusable count.
  indicator.children[0].children[1].children[1] = E::parameter("threshold");
  aggregates(q, {E::aggregate("SUM", {indicator})});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
  // A padded-row contribution of one is not the same as an absent count.
  indicator = E::call("CASE", {condition, E::literal("1"), E::literal("1")});
  aggregates(q, {E::aggregate("SUM", {indicator})});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, OptionalFixedPredicateCannotBecomePostFilter) {
  auto q = optionalChain();
  q.clauses[1].predicates = {
      E::call(">", {E::property("z", "score"), E::literal("5")}, "BOOL")};
  auto r = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].predicates.size(), 1u);
  EXPECT_TRUE(r.uses[0].remainingFilters.empty());
  EXPECT_TRUE(r.uses[0].reads[0].matchPredicates.empty());
}
TEST(IndexCandidateEnumerator, OptionalCannotBeSplitIntoTwoLeftJoins) {
  auto q = chain();
  q.inputBindings = {"x"};
  q.singletonEmptyInput = false;
  MatchClause c;
  c.optional = true;
  c.nodes = {0, 1, 2};
  c.relationships = {0, 1};
  c.boundBefore = {"x"};
  c.introduced = {"y", "z", "r", "s"};
  q.clauses = {c};
  auto r = enumerateCandidates({q}, {}, {point("X"), point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_EQ(r.candidates[0].relationships.size(), 2u);
}
TEST(IndexCandidateEnumerator, OptionalRegionDoesNotAbsorbEarlierBoundaryEdge) {
  auto q = optionalChain();
  q.relationships.push_back({"t", 2, 0, {"T"}});
  q.relationships.back().matchGroup = 1;
  q.clauses[1].nodes = {0, 1, 2};
  q.clauses[1].relationships = {1, 2};
  q.clauses[1].introduced.insert("t");
  q.groupBy = {E::variable("x"), E::variable("y")};
  aggregates(q, {E::aggregate("COUNT", {E::variable("z", "NODE")},
                              "INT64", true)});
  Limits limits;
  limits.path = 2;
  const auto result = enumerateCandidates({q}, {}, {edge("X", "Y")}, limits, true);
  ASSERT_FALSE(result.candidates.empty());
  ASSERT_TRUE(hasRule(result, "R2distinct"));
  for (const auto& candidate : result.candidates) {
    ASSERT_EQ(candidate.relationships.size(), 2u);
    for (const auto& rel : candidate.relationships)
      EXPECT_NE(rel.types, std::vector<std::string>{"R"});
  }
  for (const auto& use : result.uses) {
    EXPECT_EQ(use.remainingRelationships, std::vector<size_t>{0});
    ASSERT_EQ(use.reads.size(), 1u);
    EXPECT_TRUE(use.reads[0].optional);
    EXPECT_EQ(use.reads[0].relationships, (std::vector<size_t>{1, 2}));
  }
  // A clause cannot be split merely because its whole source exceeds the cap.
  limits.path = 1;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {edge("X", "Y")}, limits).candidates.empty());
  q.relationships.push_back({"u", 2, 0, {"T"}});
  q.relationships.back().matchGroup = 1;
  q.clauses[1].relationships.push_back(3);
  q.clauses[1].introduced.insert("u");
  limits.path = 2;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {edge("X", "Y")}, limits).candidates.empty());
}
TEST(IndexCandidateEnumerator,
     OptionalMissingPropertyDoesNotImplyMissingMatch) {
  auto q = optionalChain();
  aggregates(q, {E::aggregate("COUNT", {E::property("z", "score")})});
  auto c = point("Y");
  c.preservesGroupPresence = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {c}).candidates.empty());
}
TEST(IndexCandidateEnumerator, IndependentOptionalReadsKeepTwoCountFactors) {
  QueryPart q;
  q.source = "optional-product";
  q.inputBindings = {"y"};
  q.singletonEmptyInput = false;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}, {"w", {"Z"}}};
  q.relationships = {{"s1", 0, 1, {"S"}}, {"s2", 0, 2, {"S"}}};
  q.relationships[1].matchGroup = 1;
  MatchClause a;
  a.optional = true;
  a.nodes = {0, 1};
  a.relationships = {0};
  a.boundBefore = {"y"};
  a.introduced = {"z", "s1"};
  MatchClause b;
  b.optional = true;
  b.position = 1;
  b.nodes = {0, 2};
  b.relationships = {1};
  b.boundBefore = {"y", "z", "s1"};
  b.introduced = {"w", "s2"};
  q.clauses = {a, b};
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.views = 2;
  auto r = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  bool product = false;
  for (const auto& u : r.uses)
    if (u.definitions.size() == 2) {
      product = true;
      EXPECT_EQ(u.definitions[0], u.definitions[1]);
      EXPECT_EQ(u.recoveries[0].reads, (std::vector<size_t>{0, 1}));
      EXPECT_TRUE(u.reads[0].optional && u.reads[1].optional);
    }
  EXPECT_TRUE(product);
}
TEST(IndexCandidateEnumerator, OptionalOuterPredicateRemainsOnTheRead) {
  auto q = optionalChain();
  q.clauses[1].predicates = {
      E::call(">", {E::property("x", "score"), E::parameter("limit")}, "BOOL")};
  auto r = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_EQ(r.candidates.size(), 1u);
  EXPECT_TRUE(r.candidates[0].predicates.empty());
  ASSERT_EQ(r.uses[0].reads[0].matchPredicates.size(), 1u);
  EXPECT_TRUE(r.uses[0].remainingFilters.empty());
}

TEST(IndexCandidateEnumerator, PhysicalTargetsHaveDistinctDefinitions) {
  QueryPart q;
  q.nodes = {{"x", {"X"}}, {"y", {"Y"}}};
  q.relationships = {{"r", 0, 1, {"R"}}};
  q.groupBy = {E::variable("x"), E::variable("y")};
  aggregates(q, {E::aggregate("COUNT")});
  auto existing = edge("X", "Y");
  existing.kind = CarrierKind::ExistingEdgeProperties;
  existing.relationshipType = "R";
  existing.sourceLabels = {"X", "Unused"};
  auto derived = existing;
  derived.kind = CarrierKind::DerivedEdge;
  derived.relationshipType = "IDX_X_Y";
  auto duplicate = existing;
  duplicate.sourceLabels = {"Unused", "X", "X"};
  auto result =
      enumerateCandidates({q}, {}, {existing, derived, duplicate}, {}, true);
  ASSERT_EQ(result.candidates.size(), 2u);
  ASSERT_EQ(result.uses.size(), 2u);
  EXPECT_NE(result.candidates[0].definitionKey,
            result.candidates[1].definitionKey);
  EXPECT_EQ(result.candidates[0].logicalDefinitionKey,
            result.candidates[1].logicalDefinitionKey);
  // Existing-edge computations are restricted to their physical carrier domain.
  EXPECT_NE(result.candidates[0].toCypher(), result.candidates[1].toCypher());
  bool sawExisting = false, sawDerived = false;
  for (const auto& candidate : result.candidates) {
    ASSERT_TRUE(candidate.storage);
    const auto use = std::find_if(
        result.uses.begin(), result.uses.end(), [&](const auto& u) {
          return u.definitions[0] == candidate.definitionKey;
        });
    ASSERT_NE(use, result.uses.end());
    ASSERT_EQ(use->reads.size(), 1u);
    if (candidate.storage->kind == CarrierKind::ExistingEdgeProperties) {
      sawExisting = true;
      EXPECT_EQ(candidate.storage->relationshipType, "R");
      EXPECT_EQ(use->reads[0].carriers, (std::vector<size_t>{0, 2}));
    } else {
      sawDerived = true;
      EXPECT_EQ(candidate.storage->relationshipType, "IDX_X_Y");
      EXPECT_EQ(use->reads[0].carriers, (std::vector<size_t>{1}));
    }
    EXPECT_EQ(candidate.storage->sourceLabels,
              (std::vector<std::string>{"Unused", "X"}));
  }
  EXPECT_TRUE(sawExisting && sawDerived);
  auto withoutUses = enumerateCandidates({q}, {}, {existing, derived});
  auto reordered = enumerateCandidates({q}, {}, {derived, duplicate});
  ASSERT_EQ(withoutUses.candidates.size(), result.candidates.size());
  ASSERT_EQ(reordered.candidates.size(), result.candidates.size());
  EXPECT_TRUE(withoutUses.uses.empty());
  for (size_t i = 0; i < result.candidates.size(); ++i) {
    EXPECT_TRUE(withoutUses.candidates[i].storage.has_value());
    EXPECT_EQ(result.candidates[i].definitionKey,
              withoutUses.candidates[i].definitionKey);
    EXPECT_EQ(result.candidates[i].definitionKey,
              reordered.candidates[i].definitionKey);
  }
}

TEST(IndexCandidateEnumerator, PhysicalCarrierProductsShareTheWorkBudget) {
  auto leftA = edge("X", "Y"), leftB = leftA;
  leftA.relationshipType = "IDX_LEFT_A";
  leftB.relationshipType = "IDX_LEFT_B";
  auto rightA = edge("Y", "Z"), rightB = rightA;
  rightA.relationshipType = "IDX_RIGHT_A";
  rightB.relationshipType = "IDX_RIGHT_B";
  const std::vector<Carrier> carriers{leftA, leftB, rightA, rightB};
  Limits limits;
  limits.path = 1;
  limits.views = 2;
  auto full = enumerateCandidates({chain()}, {}, carriers, limits, true);
  ASSERT_EQ(full.candidates.size(), 4u);
  EXPECT_EQ(full.uses.size(), 8u);
  EXPECT_EQ(full.combinations, 8u);
  EXPECT_FALSE(full.truncated);
  EXPECT_TRUE(hasRule(full, "R7"));
  limits.maxCombinations = 5;
  auto bounded = enumerateCandidates({chain()}, {}, carriers, limits, true);
  EXPECT_TRUE(bounded.truncated);
  EXPECT_EQ(bounded.combinations, 5u);
  EXPECT_EQ(bounded.uses.size(), 5u);
  std::set<std::string> witnessed;
  for (const auto& use : bounded.uses)
    witnessed.insert(use.definitions.begin(), use.definitions.end());
  for (const auto& candidate : bounded.candidates)
    EXPECT_TRUE(witnessed.contains(candidate.definitionKey));
  auto withoutUses = enumerateCandidates({chain()}, {}, carriers, limits);
  ASSERT_EQ(withoutUses.candidates.size(), bounded.candidates.size());
  EXPECT_EQ(withoutUses.combinations, bounded.combinations);
  EXPECT_TRUE(withoutUses.truncated);
  for (size_t i = 0; i < bounded.candidates.size(); ++i)
    EXPECT_EQ(withoutUses.candidates[i].definitionKey,
              bounded.candidates[i].definitionKey);
}

TEST(IndexCandidateEnumerator, CarrierProofsDoNotCreateNewPhysicalTargets) {
  auto nullable = point("Y"), countOnly = nullable;
  countOnly.preservesNull = false;
  countOnly.scalarTypes = {"INT64"};
  EXPECT_EQ(nullable.structuralKey(), countOnly.structuralKey());
  auto result =
      enumerateCandidates({chain()}, {}, {nullable, countOnly}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  ASSERT_EQ(result.uses.size(), 1u);
  EXPECT_EQ(result.uses[0].reads[0].carriers, (std::vector<size_t>{0, 1}));
  ASSERT_TRUE(result.candidates[0].storage);
  EXPECT_FALSE(result.candidates[0].storage->preservesNull);
  EXPECT_EQ(result.candidates[0].storage->scalarTypes,
            (std::set<std::string>{"INT64"}));
  auto reordered = enumerateCandidates({chain()}, {}, {countOnly, nullable});
  ASSERT_EQ(reordered.candidates.size(), 1u);
  EXPECT_EQ(reordered.candidates[0].definitionKey,
            result.candidates[0].definitionKey);
  EXPECT_EQ(reordered.candidates[0].storage->preservesNull,
            result.candidates[0].storage->preservesNull);
  EXPECT_EQ(reordered.candidates[0].storage->scalarTypes,
            result.candidates[0].storage->scalarTypes);
  auto sum = chain();
  aggregates(sum, {E::aggregate("SUM", {E::property("z", "score")})});
  auto withNulls =
      enumerateCandidates({sum}, exact(), {countOnly, nullable}, {}, true);
  ASSERT_EQ(withNulls.candidates.size(), 1u);
  EXPECT_TRUE(withNulls.candidates[0].storage->preservesNull);
  ASSERT_EQ(withNulls.uses.size(), 1u);
  EXPECT_EQ(withNulls.uses[0].reads[0].carriers, (std::vector<size_t>{1}));
}

TEST(IndexCandidateEnumerator, ZeroLocalLimitDoesNotDiscardColumnSubsets) {
  auto carrier = point("Y");
  carrier.resolvesDestinationId = false;
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  // Any stored node of this nested total expression recovers the output. All
  // depend on a hidden binding, so this remains a meaningful column search
  // after constant and exposed-key-only projections have been removed.
  auto expression = E::property("z", "score");
  for (size_t i = 0; i < 9; ++i)
    expression = E::call("F" + std::to_string(i), {expression});
  q.outputs = {expression};
  Constraints proof;
  proof.relationships = {{{"S"}, true, true, false}};
  auto capped = enumerateCandidates({q}, proof, {carrier});
  EXPECT_EQ(capped.candidates.size(), 127u);  // The empty local set fails use.
  EXPECT_TRUE(capped.truncated);
  Limits unlimited;
  unlimited.local = 0;
  auto full = enumerateCandidates({q}, proof, {carrier}, unlimited);
  EXPECT_EQ(full.candidates.size(), 175u);  // C(10,1)+...+C(10,3).
  EXPECT_FALSE(full.truncated);
}

TEST(IndexCandidateEnumerator,
     OverlappingPrefixesDoNotConsumeValidationBudget) {
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT"),
                 E::aggregate("COUNT", {E::property("y", "id")})});
  Limits limits;
  limits.views = 3;
  limits.maxCombinations = 3;
  auto result = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  // Three singleton column sets; every pair/triple covers the same edge.
  EXPECT_EQ(result.combinations, 3u);
  EXPECT_FALSE(result.truncated);
  EXPECT_EQ(result.candidates.size(), 2u);
  EXPECT_GT(result.pruned["overlapping_edges"], 0u);
}

TEST(IndexCandidateEnumerator, InducedRegionIncludesChordBeforeApplyingAtomLimit) {
  auto q = chain();
  q.relationships.push_back({"t", 2, 0, {"T"}});
  Limits limits;
  limits.path = 2;
  auto result =
      enumerateCandidates({q}, {}, {point("Y"), edge("X", "Z")}, limits, true);
  EXPECT_GT(result.pruned["shared_binding_hidden"], 0u);
  EXPECT_GT(result.pruned["induced_region_relationship_limit"], 0u);
  for (const auto& candidate : result.candidates)
    EXPECT_NE(candidate.relationships.size(), 2u);
  limits.path = 3;
  result = enumerateCandidates({q}, {}, {edge("X", "Z")}, limits, true);
  bool found = false;
  for (const auto& candidate : result.candidates)
    if (candidate.nodes.size() == 3) {
      found = true;
      EXPECT_EQ(candidate.relationships.size(), 3u);
      std::set<std::string> types;
      for (const auto& relationship : candidate.relationships)
        types.insert(relationship.types.begin(), relationship.types.end());
      EXPECT_EQ(types, (std::set<std::string>{"R", "S", "T"}));
    }
  EXPECT_TRUE(found);
}

TEST(IndexCandidateEnumerator, BoundaryPruningUsesResolvedRecursiveEndpoint) {
  auto q = recursiveQuery();
  q.nodes.push_back({"w", {"W"}});
  q.relationships.push_back({"s", 1, 2, {"S"}});
  q.outputs.push_back(E::variable("w"));
  auto result =
      enumerateCandidates({q}, recursiveProof(), {point("X")}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].kind, CandidateKind::EndpointMapping);
  EXPECT_EQ(result.candidates[0].keys.size(), 1u);
  ASSERT_EQ(result.uses.size(), 1u);
  EXPECT_EQ(result.uses[0].remainingRelationships, (std::vector<size_t>{1}));
}

TEST(IndexCandidateEnumerator, PartialAggregateFinalizerStaysOnline) {
  auto q = chain();
  const auto finalizer =
      E::call("/", {q.aggregates[0], E::literal("0")}, "INT64", false);
  q.outputs[1] = finalizer;
  q.postExpressions = {E::call(">", {finalizer, E::literal("2")}, "BOOL")};
  auto result = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  EXPECT_TRUE(result.diagnostics.empty());
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_TRUE(hasRule(result, "R2a"));
  EXPECT_EQ(result.candidates[0].columns.size(), 1u);
  EXPECT_EQ(result.candidates[0].columns[0].kind, ColumnKind::CountRows);
  EXPECT_EQ(result.candidates[0].toCypher().find('/'), std::string::npos);
  auto random = E::call("RANDOM", {});
  random.deterministic = false;
  q.postExpressions.push_back(random);
  EXPECT_FALSE(enumerateCandidates({q}, {}, {point("Y")}).diagnostics.empty());
}

TEST(IndexCandidateEnumerator, PartialPreAggregateExpressionsRemainRejected) {
  const auto partial = E::call(
      "/", {E::property("x", "score"), E::literal("0")}, "INT64", false);
  auto q = chain();
  q.predicates = {E::call(">", {partial, E::literal("2")}, "BOOL")};
  // The filter stays online only for exact lookups, never for regrouping.
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).uses.empty());
  q = chain();
  q.groupBy = {partial};
  EXPECT_FALSE(enumerateCandidates({q}, {}, {point("Y")}).diagnostics.empty());
  q = chain();
  aggregates(q, {E::aggregate("SUM", {partial})});
  EXPECT_FALSE(
      enumerateCandidates({q}, exact(), {point("Y")}).diagnostics.empty());
}

TEST(IndexCandidateEnumerator, GraphNullUsesContextWithoutLosingItsType) {
  for (const auto& type :
       {"NODE", "REL", "RECURSIVE_REL", "NODE(LABELS(Person,City,Restaurant,))",
        "REL(LABELS(HAS_RESTAURANT,))",
        "RECURSIVE_REL(_NODES NODE[],_RELS REL[])"}) {
    SCOPED_TRACE(type);
    auto value = E::literal("NULL", type);
    EXPECT_EQ(value.toCypher(), "NULL");
    EXPECT_NE(value.structuralKey(), E::literal("NULL", "ANY").structuralKey());
    value.nullable = false;
    EXPECT_THROW(value.toCypher(), std::invalid_argument);
  }
  const auto nodeNull = E::literal("NULL", "NODE(LABELS(Restaurant,))");
  auto operand =
      E::call("CASE", {E::literal("true", "BOOL"), E::variable("z"), nodeNull},
              "NODE(LABELS(Restaurant,))");
  const auto count = E::aggregate("COUNT", {operand}).toCypher();
  EXPECT_EQ(count, "COUNT(CASE WHEN true THEN `z` ELSE NULL END)");
  EXPECT_EQ(E::literal("NULL", "INT64").toCypher(), "CAST(NULL, 'INT64')");
}
TEST(IndexCandidateEnumerator, ExternalAggregatesKeepBagPreservingProjection) {
  Constraints proof;
  proof.relationships = {{{"S"}, true, true, false}};
  for (const auto& name : {"COUNT", "SUM", "MIN", "MAX", "COLLECT"}) {
    auto q = chain();
    aggregates(
        q, {E::aggregate(name, {E::property("z", "score")},
                         std::string(name) == "COLLECT" ? "INT64[]" : "INT64",
                         true)});
    auto result = enumerateCandidates({q}, proof, {point("Y")}, {}, true);
    EXPECT_GT(countKind(result, CandidateKind::Projection), 0u) << name;
    EXPECT_TRUE(
        std::any_of(result.uses.begin(), result.uses.end(),
                    [](const auto& use) { return use.recoveries.empty(); }))
        << name;
  }
  auto unknown = chain();
  aggregates(unknown,
             {E::aggregate("UNDECLARED", {E::property("z", "score")})});
  EXPECT_TRUE(
      enumerateCandidates({unknown}, proof, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator, ExtremaRegroupWithoutArithmeticOrNullDefaults) {
  auto q = chain();
  aggregates(q, {E::aggregate("MIN", {E::property("z", "score")}),
                 E::aggregate("MAX", {E::property("z", "score")})});
  auto result = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(hasRule(result, "R9min"));
  EXPECT_TRUE(hasRule(result, "R9max"));
  EXPECT_NE(result.candidates[0].toCypher().find("MIN("), std::string::npos);
  EXPECT_NE(result.candidates[0].toCypher().find("MAX("), std::string::npos);
  auto carrier = point("Y");
  carrier.preservesNull = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());

  q = optionalChain();
  aggregates(
      q, {E::aggregate("MIN", {E::call("COALESCE", {E::property("z", "score"),
                                                    E::literal("-1")})})});
  result = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_FALSE(result.uses.empty());
  const auto& missing = result.uses[0].recoveries[0].noMatchOperand;
  ASSERT_TRUE(missing);
  EXPECT_EQ(missing->name, "COALESCE");
  EXPECT_TRUE(missing->children[0].nullable);
  EXPECT_EQ(missing->children[1].name, "-1");
}
TEST(IndexCandidateEnumerator, FloatingExtremaNeedOrderInvariantDomain) {
  auto q = chain();
  aggregates(q, {E::aggregate("MIN", {E::property("z", "score", "DOUBLE")},
                              "DOUBLE")});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
  EXPECT_TRUE(
      enumerateCandidates({q}, exact(), {point("Y")}).candidates.empty());
  Constraints proof;
  proof.orderedExtrema = true;
  EXPECT_TRUE(hasRule(enumerateCandidates({q}, proof, {point("Y")}, {}, true),
                      "R9min"));
  q.nodes.erase(q.nodes.begin());
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.groupBy = {E::variable("y")};
  aggregates(q, q.aggregates);
  const auto complete = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  EXPECT_EQ(countKind(complete, CandidateKind::CompleteAggregate), 1u);
  EXPECT_FALSE(hasRule(complete, "R9min"));
}
TEST(IndexCandidateEnumerator, DistinctCountsRequireOneLocalSetPerFinalGroup) {
  auto q = chain();
  Limits limits;
  limits.path = 1;
  q.groupBy = {E::variable("y")};
  aggregates(
      q, {E::aggregate("COUNT", {E::property("z", "score")}, "INT64", true)});
  auto result = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(hasRule(result, "R2distinct"));
  EXPECT_FALSE(hasRule(result, "R2b"));
  EXPECT_NE(result.candidates[0].toCypher().find("COUNT(DISTINCT"),
            std::string::npos);

  q.groupBy = {E::variable("x")};
  aggregates(q, q.aggregates);
  EXPECT_TRUE(
      enumerateCandidates({q}, {}, {point("Y")}, limits).candidates.empty());
  q.groupBy = {E::property("y", "id")};
  aggregates(q, q.aggregates);
  EXPECT_TRUE(hasRule(enumerateCandidates({q}, {}, {point("Y")}, limits, true),
                      "R2distinct"));
  q.groupBy = {E::property("y", "category")};
  aggregates(q, q.aggregates);
  result = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  EXPECT_FALSE(hasRule(result, "R2distinct"));
  // Upstream existence summaries can remove irrelevant multiplicity while
  // leaving the original DISTINCT operand online. They do not merge sets.
  for (const auto& candidate : result.candidates)
    EXPECT_EQ(candidate.kind, CandidateKind::Existence);
  q.groupBy = {E::property("y", "id")};
  aggregates(q, q.aggregates);
  q.nodes[1].labels.push_back("Other");
  auto carrier = point("Y");
  carrier.sourceLabels.push_back("Other");
  result = enumerateCandidates({q}, {}, {carrier}, limits, true);
  EXPECT_FALSE(hasRule(result, "R2distinct"));
  for (const auto& candidate : result.candidates)
    EXPECT_EQ(candidate.kind, CandidateKind::Existence);
}
TEST(IndexCandidateEnumerator, DistinctCountsDoNotHideVaryingResidualFilters) {
  auto q = chain();
  q.groupBy = {E::variable("y")};
  aggregates(
      q, {E::aggregate("COUNT", {E::property("z", "score")}, "INT64", true)});
  q.predicates = {E::call(
      ">", {E::property("z", "score"), E::property("x", "threshold")}, "BOOL")};
  Limits limits;
  limits.path = 1;
  EXPECT_TRUE(
      enumerateCandidates({q}, {}, {point("Y")}, limits).candidates.empty());
}
TEST(IndexCandidateEnumerator, PartitionedDistinctNeedsProvedEntityOwnership) {
  auto q = chain();
  aggregates(q, {E::aggregate("COUNT", {E::variable("z", "NODE")},
                              "INT64", true)});
  Limits limits;
  limits.path = 1;
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, {}, {point("Y")}, limits, true),
                       "R2partition"));
  Constraints constraints;
  constraints.relationships = {{{"S"}, false, false, true}};
  auto result = enumerateCandidates({q}, constraints, {point("Y")}, limits, true);
  ASSERT_TRUE(hasRule(result, "R2partition"));
  bool checked = false;
  for (const auto& use : result.uses)
    for (const auto& recovery : use.recoveries)
      if (recovery.rule == "R2partition") {
        checked = true;
        EXPECT_EQ(recovery.deduplicateBindings,
                  (std::vector<std::string>{"x", "y"}));
      }
  EXPECT_TRUE(checked);
  // At most one child per owner does not prevent the child being shared.
  constraints.relationships[0].atMostOneIncoming = false;
  constraints.relationships[0].atMostOneOutgoing = true;
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, constraints, {point("Y")},
                                          limits, true), "R2partition"));
}
TEST(IndexCandidateEnumerator, RuntimeUniqueSelectorFixesOneDistinctSetWithoutSpecializingIt) {
  auto q = chain();
  aggregates(q, {E::aggregate("COUNT", {E::variable("z")}, "INT64", true)});
  q.predicates = {E::call("=", {E::property("y", "name", "STRING"),
                                E::parameter("selector", "STRING")}, "BOOL")};
  Limits limits;
  limits.path = 1;
  Constraints constraints;
  auto evaluate = [&] {
    return enumerateCandidates({q}, constraints, {point("Y")}, limits, true);
  };
  EXPECT_FALSE(hasRule(evaluate(), "R2distinct"));
  constraints.uniqueProperties["Y"] = {"name"};
  EXPECT_FALSE(hasRule(evaluate(), "R2distinct"));
  constraints.nonNullProperties["Y"] = {"name"};
  auto first = evaluate();
  ASSERT_TRUE(hasRule(first, "R2distinct"));
  ASSERT_EQ(first.candidates.size(), 1u);
  EXPECT_EQ(first.candidates[0].toCypher().find('$'), std::string::npos);
  EXPECT_EQ(first.candidates[0].toCypher().find("selector"), std::string::npos);
  q.predicates[0].children[1] = E::parameter("anotherRuntimeValue", "STRING");
  auto second = evaluate();
  ASSERT_EQ(second.candidates.size(), 1u);
  EXPECT_EQ(first.candidates[0].definitionKey, second.candidates[0].definitionKey);
  EXPECT_EQ(second.uses[0].remainingFilters.size(), 1u);
  q.predicates[0].children[1] = E::parameter("coercedValue", "INT64");
  EXPECT_FALSE(hasRule(evaluate(), "R2distinct"));
  q.predicates[0].children[1] = E::parameter("selector", "STRING");
  q.predicates = {E::call("OR", {q.predicates[0], E::literal("true", "BOOL")}, "BOOL")};
  EXPECT_FALSE(hasRule(evaluate(), "R2distinct"));
}
TEST(IndexCandidateEnumerator, PartitionedDistinctRejectsScalarsAndOtherAggregates) {
  auto q = chain();
  Constraints constraints;
  constraints.relationships = {{{"S"}, false, false, true}};
  Limits limits;
  limits.path = 1;
  aggregates(q, {E::aggregate("COUNT", {E::property("z", "score")},
                              "INT64", true)});
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, constraints, {point("Y")},
                                          limits, true), "R2partition"));
  auto count = E::aggregate("COUNT", {E::variable("z", "NODE")}, "INT64", true);
  aggregates(q, {count, E::aggregate("COUNT")});
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, constraints, {point("Y")},
                                          limits, true), "R2partition"));
  q.groupBy = {E::property("x", "category")};
  aggregates(q, {count});
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, constraints, {point("Y")},
                                          limits, true), "R2partition"));
  q.groupBy = {E::variable("x"), E::property("x", "possiblyNaN", "DOUBLE")};
  aggregates(q, {count});
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, constraints, {point("Y")},
                                          limits, true), "R2partition"));
}
TEST(IndexCandidateEnumerator, PartitionedDistinctKeepsOptionalEmptyGroups) {
  auto q = optionalChain();
  aggregates(q, {E::aggregate("COUNT", {E::variable("z", "NODE")},
                              "INT64", true)});
  Constraints constraints;
  constraints.relationships = {{{"S"}, false, false, true}};
  auto result = enumerateCandidates({q}, constraints, {point("Y")}, {}, true);
  ASSERT_TRUE(hasRule(result, "R2partition"));
  for (const auto& use : result.uses)
    for (const auto& recovery : use.recoveries)
      if (recovery.rule == "R2partition") {
        ASSERT_TRUE(recovery.noMatchOperand);
        EXPECT_TRUE(recovery.noMatchOperand->nullable);
      }
}
TEST(IndexCandidateEnumerator, PartitionedDistinctRelationshipFixesItsEndpoints) {
  auto q = chain();
  aggregates(q, {E::aggregate("COUNT", {E::variable("s", "REL")},
                              "INT64", true)});
  Limits limits;
  limits.path = 1;
  // Parallel S edges are different counted entities, each with one source.
  EXPECT_TRUE(hasRule(enumerateCandidates({q}, {}, {point("Y")}, limits, true),
                      "R2partition"));
  q.relationships[1].directed = false;
  EXPECT_FALSE(hasRule(enumerateCandidates({q}, {}, {point("Y")}, limits, true),
                       "R2partition"));
}
TEST(IndexCandidateEnumerator, PartitionedDistinctComposesRecursiveRootAndForumOwnership) {
  QueryPart q;
  q.source = "forum-message-summary";
  q.nodes = {{"f", {"Forum"}}, {"p", {"Person"}},
             {"root", {"Post"}}, {"m", {"Message"}}};
  q.relationships = {{"member", 0, 1, {"MEMBER"}},
                     {"container", 0, 2, {"CONTAINER"}},
                     {"reply", 3, 2, {"REPLY"}},
                     {"creator", 3, 1, {"CREATOR"}}};
  q.relationships[2].recursive = true;
  q.relationships[2].lowerBound = 0;
  q.relationships[2].upperBound = std::numeric_limits<uint64_t>::max();
  q.inputBindings = {"f"};
  q.singletonEmptyInput = false;
  q.groupBy = {E::property("p", "id")};
  aggregates(q, {E::aggregate("COUNT", {E::variable("m")}, "INT64", true)});
  MatchClause first;
  first.boundBefore = {"f"};
  first.introduced = {"p", "member"};
  first.nodes = {0, 1};
  first.relationships = {0};
  MatchClause optional;
  optional.position = 1;
  optional.optional = true;
  optional.boundBefore = {"f", "p", "member"};
  optional.introduced = {"root", "m", "container", "reply", "creator"};
  optional.nodes = {0, 1, 2, 3};
  optional.relationships = {1, 2, 3};
  q.clauses = {first, optional};
  for (size_t i = 1; i < q.relationships.size(); ++i)
    q.relationships[i].matchGroup = 1;
  // The optional region must not omit an internal mandatory edge. Model the
  // optional computation in the following QueryPart, whose input carries f,p.
  q.inputBindings.insert("p");
  q.relationships.erase(q.relationships.begin());
  q.clauses.erase(q.clauses.begin());
  q.clauses[0].relationships = {0, 1, 2};
  Constraints constraints;
  constraints.relationships = {{{"CONTAINER"}, false, false, true}};
  RecursiveConstraint recursive;
  recursive.sourceLabels = {"Message"};
  recursive.destinationLabels = {"Post"};
  recursive.relationshipTypes = {"REPLY"};
  recursive.lowerBound = 0;
  recursive.finiteMatches = recursive.uniqueDestination = true;
  // DISTINCT tolerates repeated paths to the same unique root; no CREATOR
  // uniqueness is needed because the final group already fixes Person.
  constraints.recursivePaths = {recursive};
  auto evaluate = [&] {
    return enumerateCandidates({q}, constraints, {edge("Forum", "Person")}, {}, true);
  };
  EXPECT_TRUE(hasRule(evaluate(), "R2partition"));
  constraints.recursivePaths[0].uniqueDestination = false;
  EXPECT_FALSE(hasRule(evaluate(), "R2partition"));
  constraints.recursivePaths[0].uniqueDestination = true;
  constraints.relationships.clear();
  EXPECT_FALSE(hasRule(evaluate(), "R2partition"));
}
TEST(IndexCandidateEnumerator, FloatingDistinctDoesNotAssumeReflexiveEquality) {
  auto q = chain();
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT", {E::property("z", "score", "DOUBLE")},
                              "INT64", true)});
  Limits limits;
  limits.path = 1;
  EXPECT_TRUE(
      enumerateCandidates({q}, {}, {point("Y")}, limits).candidates.empty());
  q.nodes.erase(q.nodes.begin());
  q.relationships = {{"s", 0, 1, {"S"}}};
  auto result = enumerateCandidates({q}, {}, {point("Y")}, limits, true);
  EXPECT_EQ(countKind(result, CandidateKind::CompleteAggregate), 1u);
  EXPECT_FALSE(hasRule(result, "R2distinct"));
}
TEST(IndexCandidateEnumerator, OptionalDistinctRejectsUnknownPaddedSetUnion) {
  auto q = optionalChain();
  q.groupBy = {E::variable("y")};
  aggregates(
      q, {E::aggregate("COUNT", {E::property("z", "score")}, "INT64", true)});
  auto result = enumerateCandidates({q}, {}, {point("Y")}, {}, true);
  ASSERT_TRUE(hasRule(result, "R2distinct"));
  ASSERT_FALSE(result.uses.empty());
  ASSERT_TRUE(result.uses[0].recoveries[0].noMatchOperand);
  EXPECT_TRUE(result.uses[0].recoveries[0].noMatchOperand->nullable);
  aggregates(q, {E::aggregate("COUNT",
                              {E::call("COALESCE", {E::property("z", "score"),
                                                    E::literal("-1")})},
                              "INT64", true)});
  EXPECT_TRUE(enumerateCandidates({q}, {}, {point("Y")}).candidates.empty());
}
TEST(IndexCandidateEnumerator,
     MixedRecursiveSourcesPreserveCountsAndFiniteness) {
  auto q = chain();
  q.relationships[0].recursive = true;
  q.relationships[0].upperBound = 7;
  auto proof = recursiveProof();
  proof.recursivePaths[0].destinationLabels = {"Y"};
  proof.recursivePaths[0].upperBound = 7;
  proof.recursivePaths[0].uniqueSource = false;
  const auto isWhole = [](const auto& c) {
    return c.relationships.size() == 2 &&
           std::any_of(c.relationships.begin(), c.relationships.end(),
                       [](const auto& r) { return r.recursive; });
  };
  auto result = enumerateCandidates({q}, proof, {point("X")}, {}, true);
  EXPECT_TRUE(
      std::any_of(result.candidates.begin(), result.candidates.end(), isWhole));
  EXPECT_TRUE(hasRule(result, "R2a"));
  proof.recursivePaths[0].finiteMatches = false;
  result = enumerateCandidates({q}, proof, {point("X")});
  EXPECT_FALSE(
      std::any_of(result.candidates.begin(), result.candidates.end(), isWhole));
}
TEST(IndexCandidateEnumerator, MixedRecursiveProjectionNeedsFunctionalProof) {
  auto q = chain();
  q.groupBy.clear();
  q.aggregates.clear();
  q.outputs = {E::variable("x"), E::property("z", "name", "STRING")};
  q.relationships[0].recursive = true;
  q.relationships[0].upperBound = UINT64_MAX;
  auto proof = recursiveProof();
  proof.recursivePaths[0].destinationLabels = {"Y"};
  proof.recursivePaths[0].uniqueSource = false;
  proof.relationships = {{{"S"}, true, true, false}};
  auto result = enumerateCandidates({q}, proof, {point("X")});
  EXPECT_GT(countKind(result, CandidateKind::Projection), 0u);
  proof.recursivePaths[0].uniquePath = false;
  result = enumerateCandidates({q}, proof, {point("X")});
  EXPECT_EQ(countKind(result, CandidateKind::Projection), 0u);
}
TEST(IndexCandidateEnumerator, ExistingCarrierUsesMandatoryRelativeDomain) {
  auto q = chain();
  q.groupBy = {E::variable("x"), E::variable("z")};
  aggregates(q, {E::aggregate("COUNT")});
  q.relationships.push_back({"carrier", 0, 2, {"TARGET"}});
  auto carrier = edge("X", "Z");
  carrier.kind = CarrierKind::ExistingEdgeProperties;
  carrier.coversAllKeys = false;
  carrier.relationshipType = "TARGET";
  const auto isLocal = [](const auto& c) {
    return c.kind == CandidateKind::Aggregate && c.relationships.size() == 3;
  };
  auto result = enumerateCandidates({q}, {}, {carrier}, {}, true);
  auto candidate =
      std::find_if(result.candidates.begin(), result.candidates.end(), isLocal);
  ASSERT_NE(candidate, result.candidates.end());
  EXPECT_FALSE(candidate->storage->coversAllKeys);
  EXPECT_NE(candidate->toCypher().find("[:`TARGET`]"), std::string::npos);

  q.relationships.back().directed = false;
  result = enumerateCandidates({q}, {}, {carrier});
  EXPECT_FALSE(
      std::any_of(result.candidates.begin(), result.candidates.end(), isLocal));
  q.relationships.pop_back();
  EXPECT_TRUE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());
  q.inputBindings = {"x", "z"};
  q.singletonEmptyInput = false;
  q.carrierDomains = {{"x", "z", {"TARGET"}, true}};
  EXPECT_FALSE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());
  q.carrierDomains[0].directed = false;
  EXPECT_TRUE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());
  q.carrierDomains[0] = {"z", "x", {"TARGET"}, true};
  EXPECT_TRUE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());
  q.carrierDomains[0] = {"x", "z", {"TARGET"}, true};
  q.inputBindings.erase("z");
  EXPECT_TRUE(enumerateCandidates({q}, {}, {carrier}).candidates.empty());
}
TEST(IndexCandidateEnumerator, CompleteCyclePreservesDistinctAndExtremaGroups) {
  auto q = chain();
  q.relationships.push_back({"t", 0, 2, {"T"}});
  q.groupBy = {E::property("x", "id"), E::property("z", "id")};
  aggregates(q, {E::aggregate("COUNT", {E::variable("y")}, "INT64", true),
                 E::aggregate("MIN", {E::property("y", "score")}),
                 E::aggregate("MAX", {E::property("y", "score")})});
  auto result = enumerateCandidates({q}, {}, {edge("X", "Z")}, {}, true);
  ASSERT_EQ(countKind(result, CandidateKind::CompleteAggregate), 1u);
  auto complete = std::find_if(
      result.candidates.begin(), result.candidates.end(),
      [](const auto& c) { return c.kind == CandidateKind::CompleteAggregate; });
  ASSERT_EQ(complete->relationships.size(), 3u);
  EXPECT_EQ(complete->columns.size(), 3u);
  EXPECT_NE(complete->toCypher().find("COUNT(DISTINCT"), std::string::npos);
  Limits limits;
  limits.path = 2;
  EXPECT_EQ(countKind(enumerateCandidates({q}, {}, {edge("X", "Z")}, limits),
                      CandidateKind::CompleteAggregate),
            0u);
  limits.path = 3;
  limits.complete = false;
  EXPECT_EQ(countKind(enumerateCandidates({q}, {}, {edge("X", "Z")}, limits),
                      CandidateKind::CompleteAggregate),
            0u);
  q.singletonEmptyInput = false;
  EXPECT_EQ(countKind(enumerateCandidates({q}, {}, {edge("X", "Z")}),
                      CandidateKind::CompleteAggregate),
            0u);
}
TEST(IndexCandidateEnumerator, CompleteBranchRetainsAllPredicatesAndBudget) {
  auto q = chain();
  q.nodes.push_back({"w", {"W"}});
  q.relationships.push_back({"t", 1, 3, {"T"}});
  q.groupBy = {E::variable("y")};
  aggregates(q, {E::aggregate("COUNT", {E::variable("z")}, "INT64", true)});
  q.predicates = {
      E::call(">", {E::property("w", "score"), E::literal("0")}, "BOOL")};
  auto result = enumerateCandidates({q}, {}, {point("Y")});
  EXPECT_EQ(countKind(result, CandidateKind::CompleteAggregate), 1u);
  q.predicates[0].children[1] = E::parameter("threshold");
  EXPECT_EQ(countKind(enumerateCandidates({q}, {}, {point("Y")}),
                      CandidateKind::CompleteAggregate),
            0u);
  q.predicates.clear();
  Limits limits;
  limits.maxGenerated = 1;
  result = enumerateCandidates({q}, {}, {point("Y")}, limits);
  EXPECT_TRUE(result.truncated);
  EXPECT_LE(result.generated, 1u);
}
TEST(IndexCandidateEnumerator, ExactComputationRetainsExplicitSource) {
  Candidate candidate;
  candidate.kind = CandidateKind::Computation;
  candidate.sourceQuery = "MATCH (a)-[:R]->(b) RETURN a, count(b)";
  EXPECT_EQ(candidate.toCypher(), candidate.sourceQuery);
}
TEST(IndexCandidateEnumerator, ConstantsAndExposedKeyExpressionsStayOnline) {
  auto carrier = point("Y");
  carrier.resolvesDestinationId = false;
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  q.outputs = {E::variable("y")};
  Constraints proof;
  proof.relationships = {{{"S"}, true, true, false}};
  auto original = enumerateCandidates({q}, proof, {carrier}, {}, true);
  ASSERT_EQ(original.candidates.size(), 1u);
  q.outputs.push_back(E::literal("7"));
  q.outputs.push_back(E::literal("NULL", "INT64"));
  q.outputs.push_back(
      E::call("+", {E::property("y", "score"), E::literal("3")}));
  q.outputs.push_back(
      E::call("COALESCE", {E::property("y", "score"), E::literal("-1")}));
  auto expanded = enumerateCandidates({q}, proof, {carrier}, {}, true);
  ASSERT_EQ(expanded.candidates.size(), 1u);
  EXPECT_EQ(expanded.candidates[0].definitionKey,
            original.candidates[0].definitionKey);
  EXPECT_TRUE(expanded.candidates[0].columns.empty());
  EXPECT_EQ(expanded.uses.size(), original.uses.size());
  EXPECT_TRUE(expanded.uses[0].recoveries.empty());
  EXPECT_FALSE(expanded.truncated);
}
TEST(IndexCandidateEnumerator, HiddenDependenciesStillNeedProjectionColumns) {
  QueryPart q;
  q.nodes = {{"y", {"Y"}}, {"z", {"Z"}}};
  q.relationships = {{"s", 0, 1, {"S"}}};
  const auto hidden = E::property("z", "score");
  const auto visible = E::property("y", "weight");
  q.outputs = {E::call("+", {hidden, visible}), E::literal("17")};
  Constraints proof;
  proof.relationships = {{{"S"}, true, true, false}};
  auto result = enumerateCandidates({q}, proof, {point("Y")}, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& c : result.candidates) {
    ASSERT_FALSE(c.columns.empty());
    for (const auto& col : c.columns) {
      ASSERT_TRUE(col.expression);
      EXPECT_NE(col.expression->kind, ExpressionKind::Literal);
      // Canonical path y->z retains y as n0 and hides z as n1.
      if (col.expression->kind == ExpressionKind::Property) {
        EXPECT_EQ(col.expression->binding, "n1");
      }
    }
  }
  Limits noColumns;
  noColumns.columns = 0;
  EXPECT_TRUE(enumerateCandidates({q}, proof, {point("Y")}, noColumns)
                  .candidates.empty());
}
TEST(IndexCandidateEnumerator,
     EndpointExtrasDoNotReplaceRequiredDestinationId) {
  auto q = recursiveQuery();
  auto original =
      enumerateCandidates({q}, recursiveProof(), {point("X")}, {}, true);
  ASSERT_EQ(original.candidates.size(), 1u);
  q.outputs.push_back(E::literal("9"));
  q.outputs.push_back(E::property("x", "score"));
  q.outputs.push_back(E::property("z", "name", "STRING"));
  q.outputs.push_back(
      E::call("+", {E::property("x", "score"), E::property("z", "score")}));
  auto result =
      enumerateCandidates({q}, recursiveProof(), {point("X")}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_EQ(result.candidates[0].definitionKey,
            original.candidates[0].definitionKey);
  ASSERT_EQ(result.candidates[0].columns.size(), 1u);
  EXPECT_EQ(result.candidates[0].columns[0].kind, ColumnKind::DestinationId);
  EXPECT_FALSE(result.uses.empty());
  result =
      enumerateCandidates({q}, recursiveProof(), {edge("X", "Z")}, {}, true);
  ASSERT_EQ(result.candidates.size(), 1u);
  EXPECT_TRUE(result.candidates[0].columns.empty());
  EXPECT_FALSE(result.uses.empty());
}
TEST(IndexCandidateEnumerator, ConstantAggregateOperandsStillNeedSummaries) {
  auto q = chain();
  aggregates(q, {E::aggregate("COUNT", {E::literal("1")}),
                 E::aggregate("SUM", {E::literal("2")})});
  auto result = enumerateCandidates({q}, exact(), {point("Y")}, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  EXPECT_TRUE(hasRule(result, "R2b"));
  EXPECT_TRUE(hasRule(result, "R3a"))
      << "Literal operands remain aggregate inputs";
  for (const auto& c : result.candidates)
    for (const auto& col : c.columns)
      EXPECT_NE(col.kind, ColumnKind::Projection);
}

TEST(IndexCandidateEnumerator, InducedRegionRetainsEveryParallelEdgeOccurrence) {
  QueryPart q;
  q.nodes = {{"x", {"X"}}, {"y", {"Y"}}};
  // Two occurrences of the same type are two constraints, not a set of types.
  q.relationships = {{"r", 0, 1, {"R"}}, {"s", 0, 1, {"R"}}};
  q.groupBy = {E::variable("x")};
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 1;
  auto result = enumerateCandidates({q}, {}, {point("X")}, limits, true);
  EXPECT_TRUE(result.candidates.empty());
  EXPECT_GT(result.pruned["induced_region_relationship_limit"], 0u);
  limits.path = 2;
  result = enumerateCandidates({q}, {}, {point("X")}, limits, true);
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates) {
    EXPECT_EQ(candidate.nodes.size(), 2u);
    EXPECT_EQ(candidate.keys.size(), 1u);
    ASSERT_EQ(candidate.relationships.size(), 2u);
    EXPECT_NE(candidate.relationships[0].binding,
              candidate.relationships[1].binding);
    EXPECT_EQ(candidate.relationships[0].types,
              candidate.relationships[1].types);
  }
  for (const auto& use : result.uses)
    EXPECT_TRUE(use.remainingRelationships.empty());
}

TEST(IndexCandidateEnumerator, SingletonVertexRegionIncludesItsSelfLoop) {
  QueryPart q;
  q.nodes = {{"x", {"X"}}};
  q.relationships = {{"loop", 0, 0, {"R"}}};
  q.groupBy = {E::variable("x")};
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 1;
  auto result = enumerateCandidates({q}, {}, {point("X")}, limits, true);
  ASSERT_FALSE(result.candidates.empty());
  for (const auto& candidate : result.candidates) {
    ASSERT_EQ(candidate.nodes.size(), 1u);
    ASSERT_EQ(candidate.relationships.size(), 1u);
    EXPECT_EQ(candidate.relationships[0].source, 0u);
    EXPECT_EQ(candidate.relationships[0].destination, 0u);
  }
}

TEST(IndexCandidateEnumerator, ConnectedBranchIsEnumeratedAsPartialComputation) {
  auto q = chain();
  q.nodes.push_back({"w", {"W"}});
  q.nodes.push_back({"u", {"U"}});
  q.relationships.push_back({"t", 1, 3, {"T"}});
  q.relationships.push_back({"v", 3, 4, {"V"}});
  q.groupBy.clear();
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 3;
  limits.complete = false;
  auto result = enumerateCandidates({q}, {}, {edge("Y", "W")}, limits, true);
  std::set<std::string> definitions;
  for (const auto& candidate : result.candidates) {
    if (candidate.relationships.size() != 3)
      continue;
    std::set<std::string> types;
    for (const auto& rel : candidate.relationships)
      types.insert(rel.types.begin(), rel.types.end());
    if (types != std::set<std::string>{"R", "S", "T"})
      continue;
    EXPECT_EQ(candidate.nodes.size(), 4u);
    EXPECT_EQ(candidate.keys.size(), 2u);
    EXPECT_EQ(candidate.kind, CandidateKind::Aggregate);
    definitions.insert(candidate.definitionKey);
  }
  ASSERT_FALSE(definitions.empty())
      << "A three-arm branch cannot be discovered by simple-path DFS";
  bool foundUse = false;
  for (const auto& use : result.uses)
    if (use.definitions.size() == 1 && definitions.contains(use.definitions[0])) {
      foundUse = true;
      EXPECT_EQ(use.remainingRelationships, (std::vector<size_t>{3}));
    }
  EXPECT_TRUE(foundUse);
}

TEST(IndexCandidateEnumerator, PaperPathModeExcludesBranchCandidates) {
  auto q = chain();
  q.nodes.push_back({"w", {"W"}});
  q.nodes.push_back({"u", {"U"}});
  q.relationships.push_back({"t", 1, 3, {"T"}});
  q.relationships.push_back({"v", 3, 4, {"V"}});
  q.groupBy.clear();
  aggregates(q, {E::aggregate("COUNT")});
  Limits limits;
  limits.path = 4;
  limits.views = 3;
  limits.complete = false;
  limits.simplePathsOnly = true;
  const auto result = enumerateCandidates({q}, {}, {edge("Y", "W")}, limits, true);
  for (const auto& candidate : result.candidates) {
    std::vector<size_t> degree(candidate.nodes.size(), 0);
    ASSERT_EQ(candidate.relationships.size() + 1, candidate.nodes.size());
    for (const auto& rel : candidate.relationships) {
      ASSERT_LT(rel.source, degree.size());
      ASSERT_LT(rel.destination, degree.size());
      ++degree[rel.source];
      ++degree[rel.destination];
    }
    EXPECT_TRUE(std::all_of(degree.begin(), degree.end(),
                            [](size_t value) { return value <= 2; }));
  }
}

TEST(IndexCandidateEnumerator, FunctionalRegionReturnsEveryRequiredBoundaryIdentity) {
  auto q = chain();
  q.groupBy.clear();
  q.aggregates.clear();
  q.outputs = {E::variable("x"), E::variable("y"), E::variable("z")};
  Constraints constraints;
  constraints.relationships = {{{"R"}, false, true},
                              {{"S"}, false, true}};
  Limits limits;
  limits.columns = 2;
  const auto run = [&] {
    return enumerateCandidates({q}, constraints, {point("X")}, limits, true);
  };
  auto result = run();
  bool found = false;
  for (const auto& candidate : result.candidates)
    if (candidate.relationships.size() == 2 &&
        candidate.kind == CandidateKind::EndpointMapping) {
      found = true;
      EXPECT_EQ(candidate.keys.size(), 1u);
      ASSERT_EQ(candidate.columns.size(), 2u);
      std::set<std::string> destinations;
      for (const auto& column : candidate.columns) {
        EXPECT_EQ(column.kind, ColumnKind::DestinationId);
        ASSERT_TRUE(column.expression.has_value());
        EXPECT_EQ(column.expression->name, "id");
        destinations.insert(column.expression->binding);
      }
      EXPECT_EQ(destinations.size(), 2u);
      EXPECT_FALSE(destinations.contains(candidate.keys[0]));
    }
  ASSERT_TRUE(found);
  limits.columns = 1;
  for (const auto& candidate : run().candidates)
    EXPECT_NE(candidate.relationships.size(), 2u)
        << "One scalar column cannot restore two graph identities";
  limits.columns = 2;
  constraints.relationships.pop_back();
  for (const auto& candidate : run().candidates)
    EXPECT_NE(candidate.relationships.size(), 2u)
        << "The second endpoint needs an explicit functional dependency";
}

TEST(IndexCandidateEnumerator, SplitSameTypeEdgesRestorePhysicalEdgeInequality) {
  for (bool directed : {true, false}) {
    auto q = sameTypeChain(directed);
    q.distinct = !directed;
    auto result = enumerateSameTypeChain(q);
    bool found = false;
    for (const auto& use : result.uses) {
      if (use.reads.size() != 2)
        continue;
      found = true;
      ASSERT_EQ(use.edgeIdentityPredicates.size(), 1u);
      EXPECT_EQ(use.edgeIdentityPredicates[0].first, 0u);
      const auto& predicate = use.edgeIdentityPredicates[0].second;
      EXPECT_EQ(predicate.name, "NOT");
      ASSERT_EQ(predicate.children.size(), 1u);
      EXPECT_EQ(predicate.children[0].name, directed ? "AND" : "OR");
      auto cypher = predicate.toCypher();
      for (const auto& binding : {"x", "y", "z"})
        EXPECT_NE(cypher.find("id(`" + std::string(binding) + "`)"),
                  std::string::npos);
      if (!directed) {
        EXPECT_NE(cypher.find("OR"), std::string::npos)
            << "Reverse traversal of the same physical edge is also forbidden";
      }
    }
    ASSERT_TRUE(found);
    Limits limits;
    limits.path = 1;
    limits.views = 2;
    auto unproved = enumerateCandidates({q}, {}, {edge("P", "P")}, limits, true);
    for (const auto& use : unproved.uses)
      EXPECT_LT(use.reads.size(), 2u)
          << "Endpoint comparison identifies an edge only with a uniqueness proof";
  }
}

TEST(IndexCandidateEnumerator, OnlyParameterIndependentFilterSubsetsAreMaterialized) {
  auto q = chain();
  auto fixed = E::call("=", {E::property("z", "kind", "STRING"),
                             E::literal("fixed", "STRING")}, "BOOL");
  auto runtime = E::call("=", {E::property("z", "score"),
                               E::parameter("requestedScore")}, "BOOL");
  q.predicates = {E::call("AND", {fixed, runtime}, "BOOL")};
  auto result = enumerateCandidates({q}, {}, {edge("Y", "Z")}, {}, true);
  ASSERT_FALSE(result.candidates.empty());
  bool fixedStored = false, fixedOnline = false;
  for (const auto& candidate : result.candidates) {
    EXPECT_EQ(candidate.toCypher().find("requestedScore"), std::string::npos);
    fixedStored |= !candidate.predicates.empty();
    fixedOnline |= candidate.predicates.empty();
  }
  EXPECT_TRUE(fixedStored);
  EXPECT_TRUE(fixedOnline);
  ASSERT_FALSE(result.uses.empty());
  for (const auto& use : result.uses) {
    bool retained = false;
    for (const auto& predicate : use.remainingFilters)
      retained |= predicate.structuralKey() == runtime.structuralKey();
    EXPECT_TRUE(retained);
  }
}
}  // namespace
}  // namespace neug::index
