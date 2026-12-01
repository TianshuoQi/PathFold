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
// hasPartialCountCandidate gates FILL source binding for the partial-count
// rules. It must reject an OPTIONAL MATCH edge that both rules reject
// (recursive or not single-direction), e.g. BI15's weighted shortest path,
// so such queries do not bind every FILL source for nothing. Schema only.
#include <gtest/gtest.h>

#include <memory>
#include <string>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/rewriter/partial_count_rewriter.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"

namespace neug::binder {
namespace {

class PartialCountCandidate : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata.updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: P
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: C
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: K
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: P, destination_vertex: P, relation: MANY_TO_MANY}
    - type_name: L
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: P, destination_vertex: C, relation: MANY_TO_ONE}
)yaml"));
    context = std::make_unique<main::ClientContext>(&metadata);
  }

  bool candidate(const std::string& query) {
    auto parsed = parser::Parser::parseQuery(query);
    Binder binder(context.get());
    auto bound = binder.bind(*parsed.at(0));
    return hasPartialCountCandidate(bound->constCast<BoundRegularQuery>());
  }

  main::MetadataManager metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(PartialCountCandidate, DirectedSingleHopOptionalIsCandidate) {
  EXPECT_TRUE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:K]->(b:P) "
      "RETURN a.id, count(b)"));
}

TEST_F(PartialCountCandidate, RecursiveOptionalIsNot) {
  EXPECT_FALSE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:K*1..3]->(b:P) "
      "RETURN a.id, count(b)"));
}

TEST_F(PartialCountCandidate, UndirectedOptionalIsNot) {
  EXPECT_FALSE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:K]-(b:P) "
      "RETURN a.id, count(b)"));
}

TEST_F(PartialCountCandidate, PathBetweenBoundEndpointsIsNot) {
  // BI15 shape: an OPTIONAL path between two anchored persons.
  EXPECT_FALSE(candidate(
      "MATCH (a:P {id: 1}), (b:P {id: 2}) OPTIONAL MATCH (a)-[p:K*1..3]-(b) "
      "RETURN p IS NULL"));
}

TEST_F(PartialCountCandidate, CountProductOfSingleHopsIsCandidate) {
  EXPECT_TRUE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:K]->(b:P) "
      "OPTIONAL MATCH (a)-[:L]->(c:C) RETURN count(*)"));
}

TEST_F(PartialCountCandidate, CountProductWithRecursiveHopIsNot) {
  // The product needs every OPTIONAL hop; partial COUNT needs the last one.
  EXPECT_FALSE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:L]->(c:C) "
      "OPTIONAL MATCH (a)-[:K*1..2]->(b:P) RETURN count(*)"));
}

TEST_F(PartialCountCandidate, RecursiveHopBeforeLastSingleHopIsCandidate) {
  // Partial COUNT may still use the last single-hop OPTIONAL clause.
  EXPECT_TRUE(candidate(
      "MATCH (a:P) WHERE a.id = 1 OPTIONAL MATCH (a)-[:K*1..2]->(b:P) "
      "OPTIONAL MATCH (a)-[:L]->(c:C) RETURN count(*)"));
}

}  // namespace
}  // namespace neug::binder
