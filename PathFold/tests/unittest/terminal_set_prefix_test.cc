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
// Scalar SET retains physical relationship identity and real update work.
#include <gtest/gtest.h>
#include <cstdlib>
#include <memory>
#include <string>
#include <vector>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/updating_clause/bound_set_clause.h"
#include "neug/compiler/binder/rewriter/computation_prefix_rewriter.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/optimizer/optimizer.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/planner/execution_cost.h"
#include "neug/compiler/planner/planner.h"

namespace neug::binder {
namespace {
class TerminalSetPrefix : public ::testing::Test {
 protected:
  void SetUp() override {
    if (const auto* old = std::getenv("NEUG_DISABLE_INDEX_REWRITE")) {
      previous = old;
      hadPrevious = true;
    }
    unsetenv("NEUG_DISABLE_INDEX_REWRITE");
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
  edge_types:
    - type_name: K
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: P, destination_vertex: P, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: weight
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 1
          property_name: iv_value
          property_type:
            primitive_type: DT_DOUBLE
        - property_id: 2
          property_name: iv_present
          property_type:
            primitive_type: DT_BOOL
    - type_name: R
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: P, destination_vertex: P, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: x
          property_type:
            primitive_type: DT_SIGNED_INT64
)yaml"));
    metadata.updateStats(std::string(R"json({"vertex_type_statistics":[{"type_name":"P","count":100}],
      "edge_type_statistics":[{"type_name":"K","vertex_type_pair_statistics":[
       {"source_vertex":"P","destination_vertex":"P","count":100}]},
       {"type_name":"R","vertex_type_pair_statistics":[
       {"source_vertex":"P","destination_vertex":"P","count":100000}]}]})json"));
    context = std::make_unique<main::ClientContext>(&metadata);
  }
  void TearDown() override {
    if (hadPrevious) setenv("NEUG_DISABLE_INDEX_REWRITE", previous.c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void install(const std::string& aggregate, bool distinctSeed = false,
               const std::string& optional = "OPTIONAL MATCH",
               const std::string& forwarding = "") {
    const auto text = "FILL K(iv_value,iv_present) FROM (MATCH(a:P)-[:K]->(b:P) " +
        std::string(distinctSeed ? "WITH DISTINCT a,b " : "") + optional +
        " (a)-[r:R]->(b) WITH a,b," + aggregate + " AS n "
        "WITH a,b,CAST(n,'DOUBLE') AS value " + forwarding +
        "RETURN a.id,b.id,value,true)";
    auto parsed = parser::Parser::parseQuery(text);
    Binder binder(context.get());
    binder.bind(*parsed.at(0));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    for (const auto* entry : entries) context->getCatalog()->markExtendedIndexReady(entry->getName());
  }
  static std::string original(const std::string& aggregate) {
    return "MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
           "WITH k," + aggregate + " AS n SET k.weight=CAST(n,'DOUBLE')";
  }
  std::vector<std::string> discover(const std::string& text) {
    auto parsed = parser::Parser::parseQuery(text);
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto bound = binder.bind(*parsed.at(0));
    binder.setAllowIndexRewrite(true);
    binder.setIndexRewriteReplay({});
    rewriteComputationPrefixes(*bound, *context, &binder);
    EXPECT_TRUE(binder.getPropertyUpdateReadPrefixProof().empty());
    return binder.getIndexRewriteNextChoices();
  }
  std::unique_ptr<BoundRegularQuery> replay(const std::string& text, const std::string& choice,
                                          std::string& proof) {
    auto parsed = parser::Parser::parseQuery(text);
    Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto bound = binder.bind(*parsed.at(0));
    const auto& query = *bound->constCast<BoundRegularQuery>().getSingleQuery(0);
    const auto& oldInfo = query.getQueryPart(query.getNumQueryParts() - 1)->getUpdatingClause(0)
        ->constCast<BoundSetClause>().getInfos()[0];
    const auto oldPattern = oldInfo.pattern;
    const auto oldColumn = oldInfo.column;
    binder.setAllowIndexRewrite(true);
    binder.setIndexRewriteReplay({choice});
    rewriteComputationPrefixes(*bound, *context, &binder);
    EXPECT_TRUE(binder.indexRewriteReplayComplete());
    proof = binder.getPropertyUpdateReadPrefixProof();
    EXPECT_FALSE(proof.empty());
    const auto& changed = *bound->constCast<BoundRegularQuery>().getSingleQuery(0);
    EXPECT_EQ(changed.getNumQueryParts(), 1u);
    const auto& retained = changed.getQueryPart(0)->getUpdatingClause(0)->constCast<BoundSetClause>().getInfos()[0];
    EXPECT_EQ(retained.pattern, oldPattern);
    EXPECT_EQ(retained.column, oldColumn);
    return std::unique_ptr<BoundRegularQuery>(static_cast<BoundRegularQuery*>(bound.release()));
  }
  main::MetadataManager metadata;
  std::unique_ptr<main::ClientContext> context;
  bool hadPrevious = false;
  std::string previous;
};

TEST_F(TerminalSetPrefix, IntegerMinimumPreservesPhysicalTargetAndNonzeroWriteWork) {
  install("min(r.x)");
  const auto text = original("min(r.x)");
  const auto choices = discover(text);
  ASSERT_EQ(choices.size(), 1u);
  std::string proof;
  auto bound = replay(text, choices[0], proof);
  EXPECT_NE(proof.find("integer_extrema_duplicate_invariance"), std::string::npos);
  planner::Planner planner(context.get());
  auto plan = planner.getBestPlan(*bound);
  optimizer::Optimizer::optimize(plan.get(), context.get(), planner.getCardinalityEstimator());
  EXPECT_TRUE(plan->hasUpdate());
  const auto cost = planner::estimateExecutionCost(*plan, context.get(), {true, true});
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t writes = 0;
  for (const auto& operation : cost.operators)
    if (operation.type == "SET_PROPERTY") {
      ++writes;
      EXPECT_GT(operation.localWork, 0u);
      EXPECT_EQ(operation.inputRows, 100u);
    }
  EXPECT_EQ(writes, 1u);
  EXPECT_EQ(plan->toString().find("AGGREGATE"), std::string::npos);
  auto prepared = context->prepare(text);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  EXPECT_FALSE(prepared->isReadOnly());
  EXPECT_TRUE(prepared->indexRewriteCostCompared);
  EXPECT_FALSE(prepared->propertyUpdateReadPrefixProof.empty());
}

TEST_F(TerminalSetPrefix, CountRequiresDistinctEndpointSeedEvenWhenSnapshotCouldBeUnique) {
  install("count(r)");
  EXPECT_TRUE(discover(original("count(r)")).empty());
}

TEST_F(TerminalSetPrefix, DistinctSeedProvesCountWithoutAssumingUniqueCarrierEdges) {
  install("count(r)", true);
  const auto choices = discover(original("count(r)"));
  ASSERT_EQ(choices.size(), 1u);
  std::string proof;
  replay(original("count(r)"), choices[0], proof);
  EXPECT_NE(proof.find("distinct_endpoint_seed"), std::string::npos);
}

TEST_F(TerminalSetPrefix, GeneratedAliasForwardersPreserveCompleteSourceProof) {
  install("count(r)", true, "OPTIONAL MATCH",
          "WITH a AS x,b AS y,value AS v WITH x AS a,y AS b,v AS value ");
  const auto choices = discover(original("count(r)"));
  ASSERT_EQ(choices.size(), 1u);
  std::string proof;
  replay(original("count(r)"), choices[0], proof);
  EXPECT_NE(proof.find("distinct_endpoint_seed"), std::string::npos);
}

TEST_F(TerminalSetPrefix, ForwardingProjectionCannotHideWhere) {
  install("count(r)", true, "OPTIONAL MATCH",
          "WITH a,b,value WHERE value>1.0 ");
  EXPECT_TRUE(discover(original("count(r)")).empty());
}

TEST_F(TerminalSetPrefix, ForwardingProjectionCannotHideChangedValue) {
  install("count(r)", true, "OPTIONAL MATCH",
          "WITH a,b,value+1.0 AS value ");
  EXPECT_TRUE(discover(original("count(r)")).empty());
}

TEST_F(TerminalSetPrefix, OptionalBoundaryAndRelationshipDirectionMustAgree) {
  install("min(r.x)", false, "MATCH");
  EXPECT_TRUE(discover(original("min(r.x)")).empty());
}

TEST_F(TerminalSetPrefix, DifferentRhsCarrierPropertyAndExtraGroupingAreRejected) {
  install("min(r.x)");
  EXPECT_TRUE(discover("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
      "WITH k,min(r.x) AS n SET k.weight=CAST(n+1,'DOUBLE')").empty());
  EXPECT_TRUE(discover("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(b)-[r:R]->(a) "
      "WITH k,min(r.x) AS n SET k.weight=CAST(n,'DOUBLE')").empty());
  EXPECT_TRUE(discover("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
      "WITH k,r.x AS x,min(r.x) AS n SET k.weight=CAST(n,'DOUBLE')").empty());
  EXPECT_TRUE(discover("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
      "WITH k,min(r.x) AS n SET k.weight=CAST(n,'DOUBLE'),k.weight=1.0").empty());
  EXPECT_THROW(discover("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
      "WITH k,min(r.x) AS n SET k.iv_value=CAST(n,'DOUBLE')"), std::exception);
}
}  // namespace
}  // namespace neug::binder
