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
// Planning of a regular MATCH that is correlated with an earlier one.
// By default the planner follows develop: an equality-filtered correlated MATCH
// is re-planned uncorrelated and hash-joined (BI10), and a predicate the
// earlier MATCH can evaluate is pulled above the join, so filter push-down
// applies it on both sides (BI10 indexed, TPC-H Q20). Selection estimates keep
// selection's correlated expansion and outer-only placement. TPC-H Q20's guard
// reads a FILL state column; its plan is checked end to end by Exp-3.
#include <gtest/gtest.h>
#include <cstdlib>
#include <memory>
#include <string>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/optimizer/optimizer.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/planner/join_order/cardinality_estimator.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/planner.h"

namespace neug::planner {
namespace {

class ScopedEnv {
 public:
  ScopedEnv(const char* name, const char* value) : name_{name} {
    if (const auto* old = std::getenv(name)) {
      previous_ = old;
      hadPrevious_ = true;
    }
    if (value)
      setenv(name, value, 1);
    else
      unsetenv(name);
  }
  ~ScopedEnv() {
    if (hadPrevious_)
      setenv(name_, previous_.c_str(), 1);
    else
      unsetenv(name_);
  }

 private:
  const char* name_;
  std::string previous_;
  bool hadPrevious_ = false;
};

class CorrelatedMatchPlanning : public ::testing::Test {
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
        - property_id: 1
          property_name: v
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
        - property_id: 1
          property_name: name
          property_type:
            string:
              var_char: {max_length: 64}
      primary_keys: [id]
    - type_name: M
      type_id: 2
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
    - type_name: H
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: M, destination_vertex: P, relation: MANY_TO_ONE}
)yaml"));
    metadata.updateStats(std::string(R"json({"vertex_type_statistics":[
      {"type_name":"P","count":1000},{"type_name":"C","count":100},
      {"type_name":"M","count":100000}],
      "edge_type_statistics":[
      {"type_name":"K","vertex_type_pair_statistics":[
       {"source_vertex":"P","destination_vertex":"P","count":10000}]},
      {"type_name":"L","vertex_type_pair_statistics":[
       {"source_vertex":"P","destination_vertex":"C","count":1000}]},
      {"type_name":"H","vertex_type_pair_statistics":[
       {"source_vertex":"M","destination_vertex":"P","count":100000}]}]})json"));
    context = std::make_unique<main::ClientContext>(&metadata);
  }

  std::string plan(const std::string& query, const char* estimator) {
    ScopedEnv rewrite("NEUG_DISABLE_INDEX_REWRITE", "1");
    ScopedEnv mode("NEUG_CARDINALITY_ESTIMATOR", estimator);
    EXPECT_EQ(CardinalityEstimator::selectionEstimatesRequested(),
              estimator != nullptr);
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    auto bound = binder.bind(*parsed.at(0));
    Planner planner(context.get());
    auto best = planner.getBestPlan(*bound);
    optimizer::Optimizer::optimize(best.get(), context.get(),
                                   planner.getCardinalityEstimator());
    return best->toString();
  }

  // BI10 shape: the later MATCH filters by equality away from the shared node.
  static constexpr const char* kEqualityQuery =
      "MATCH(s:P)-[:K]->(f:P) WHERE s.id=1 WITH DISTINCT f "
      "MATCH(c:C)<-[:L]-(f)<-[:H]-(m:M) WHERE c.name='x' "
      "RETURN f.id, count(m)";
  // BI10 indexed shape: re-planned, with a predicate the earlier MATCH can
  // evaluate. It must also restrict the independently planned right side.
  static constexpr const char* kReplanPlacementQuery =
      "MATCH(s:P)-[:K]->(f:P) WHERE s.id=1 WITH DISTINCT f "
      "MATCH(c:C)<-[:L]-(f)<-[:H]-(m:M) WHERE c.name='x' AND f.v <> 7 "
      "RETURN f.id, count(m)";

  main::MetadataManager metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(CorrelatedMatchPlanning, LegacyEstimatesReplanEqualityAndHashJoin) {
  const auto text = plan(kEqualityQuery, nullptr);
  EXPECT_NE(text.find("HASH_JOIN"), std::string::npos) << text;
}

TEST_F(CorrelatedMatchPlanning, SelectionEstimatesKeepCorrelatedExpand) {
  const auto text = plan(kEqualityQuery, "selection");
  EXPECT_EQ(text.find("HASH_JOIN"), std::string::npos) << text;
}

TEST_F(CorrelatedMatchPlanning, LegacyEstimatesRestrictReplannedSideToo) {
  const auto text = plan(kReplanPlacementQuery, nullptr);
  const auto join = text.find("HASH_JOIN");
  ASSERT_NE(join, std::string::npos) << text;
  // The build side is the last child printed under the join.
  const auto build = text.rfind("CHILD:");
  ASSERT_NE(build, std::string::npos) << text;
  EXPECT_NE(text.find("NOT_EQUALS(f.v", build), std::string::npos) << text;
}

}  // namespace
}  // namespace neug::planner
