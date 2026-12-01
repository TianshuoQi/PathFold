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
// Metadata-only execution-cost regressions. No database records are opened or
// executed. Fixed operator cardinalities isolate physical payload accounting
// from the independently tested cardinality estimator.
#include <gtest/gtest.h>

#include <algorithm>
#include <functional>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/ddl/bound_create_table.h"
#include "neug/compiler/binder/expression/aggregate_function_expression.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/node_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/binder/expression/rel_expression.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/binder/rewriter/endpoint_projection_contract.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/gopt/g_alias_manager.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/optimizer/optimizer.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/planner/execution_cost.h"
#include "neug/compiler/planner/operator/extend/logical_extend.h"
#include "neug/compiler/planner/operator/extend/logical_recursive_extend.h"
#include "neug/compiler/planner/operator/logical_aggregate.h"
#include "neug/compiler/planner/operator/logical_alias_map.h"
#include "neug/compiler/planner/operator/logical_distinct.h"
#include "neug/compiler/planner/operator/logical_filter.h"
#include "neug/compiler/planner/operator/logical_get_v.h"
#include "neug/compiler/planner/operator/logical_hash_join.h"
#include "neug/compiler/planner/operator/logical_order_by.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/operator/logical_projection.h"
#include "neug/compiler/planner/operator/logical_union.h"
#include "neug/compiler/planner/operator/logical_unwind.h"
#include "neug/compiler/planner/operator/persistent/logical_set.h"
#include "neug/compiler/planner/operator/scan/logical_dummy_scan.h"
#include "neug/compiler/planner/operator/scan/logical_expressions_scan.h"
#include "neug/compiler/planner/operator/scan/logical_scan_node_table.h"
#include "neug/compiler/planner/planner.h"
#include "neug/compiler/storage/stats_manager.h"
#include "neug/compiler/transaction/transaction.h"

namespace neug::planner {
namespace {
using binder::Expression;
using binder::expression_vector;
using binder::NodeExpression;
using binder::RelExpression;
using Op = std::shared_ptr<LogicalOperator>;
constexpr uint64_t kRows = 100;

class ExecutionCostPhysicalColumns : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: V
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: x
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: name
          property_type:
            string:
              var_char: {max_length: 64}
      primary_keys: [id]
  edge_types:
    - type_name: E
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: V, destination_vertex: V, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: w
          property_type:
            primitive_type: DT_SIGNED_INT64
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
    auto prepared = context->prepare(
        "MATCH (a:V)-[e:E]->(b:V)-[f:E]->(c:V) RETURN a,b,c,e,f,a.x,b.x,c.x");
    ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
    walk(prepared->logicalPlan->getLastOperator(), [&](const Op& op) {
      if (op->getOperatorType() != LogicalOperatorType::EXTEND)
        return;
      const auto& extend = op->constCast<LogicalExtend>();
      for (const auto& node : {extend.getBoundNode(), extend.getNbrNode()})
        nodes[node->getVariableName()] = node;
      rels[extend.getRel()->getVariableName()] = extend.getRel();
    });
    ASSERT_EQ(nodes.size(), 3u);
    ASSERT_EQ(rels.size(), 2u);
    truth = std::make_shared<binder::LiteralExpression>(common::Value(true),
                                                        "test_true");
  }

  static void walk(const Op& op, const std::function<void(const Op&)>& visit) {
    visit(op);
    for (const auto& child : op->getChildren())
      walk(child, visit);
  }

  std::shared_ptr<LogicalScanNodeTable> scan(
      expression_vector properties = {}) {
    return std::make_shared<LogicalScanNodeTable>(
        nodes.at("a")->getInternalID(), nodes.at("a")->getTableIDs(),
        std::move(properties), kRows);
  }

  Op extend(Op input, const char* from, const char* to,
            const char* relationship, ExtendOpt opt = ExtendOpt::VERTEX) {
    auto result = std::make_shared<LogicalExtend>(
        nodes.at(from), nodes.at(to), rels.at(relationship),
        common::ExtendDirection::FWD, true, expression_vector{},
        std::move(input), kRows);
    result->setExtendOpt(opt);
    return result;
  }

  Op projection(Op input, expression_vector expressions, bool append = false) {
    auto result = std::make_shared<LogicalProjection>(std::move(expressions),
                                                      std::move(input));
    result->setAppend(append);
    result->setCardinality(kRows);
    return result;
  }

  Op filter(Op input, uint64_t outputRows = kRows) {
    return std::make_shared<LogicalFilter>(truth, std::move(input), outputRows);
  }

  static ExecutionCostEstimate estimate(Op input) {
    LogicalPlan plan;
    plan.setLastOperator(std::move(input));
    auto cost = estimateExecutionCost(
        plan);  // Fixed cardinalities, no catalog statistics.
    EXPECT_TRUE(cost.supported) << cost.reason;
    return cost;
  }

  static uint64_t lastWork(const ExecutionCostEstimate& cost,
                           const std::string& type) {
    for (auto it = cost.operators.rbegin(); it != cost.operators.rend(); ++it)
      if (it->type == type)
        return it->localWork;
    throw std::runtime_error("expected cost operator absent: " + type);
  }

  std::shared_ptr<Expression> aggregate(const char* name) {
    auto prepared =
        context->prepare("MATCH (a:V) RETURN count(*) AS n, sum(a.x) AS s");
    if (!prepared->isSuccess())
      throw std::runtime_error(prepared->getErrorMessage());
    std::shared_ptr<Expression> result;
    walk(prepared->logicalPlan->getLastOperator(), [&](const Op& op) {
      if (op->getOperatorType() != LogicalOperatorType::AGGREGATE)
        return;
      for (const auto& expression :
           op->constCast<LogicalAggregate>().getAggregates())
        if (expression->constCast<binder::AggregateFunctionExpression>()
                .getFunction()
                .name == name)
          result = expression;
    });
    if (!result)
      throw std::runtime_error(std::string("aggregate absent: ") + name);
    return result;
  }

  void sourceStats(uint64_t vertices = 100, uint64_t edges = 200,
                   bool moments = false) {
    auto stats =
        "{\"vertex_type_statistics\":[{\"type_name\":\"V\",\"count\":" +
        std::to_string(vertices) +
        "}],\"edge_type_statistics\":[{\"type_name\":\"E\","
        "\"vertex_type_pair_statistics\":[{\"source_vertex\":\"V\","
        "\"destination_vertex\":\"V\",\"count\":" +
        std::to_string(edges) + "}]}]";
    if (moments) {
      const std::string out =
          R"({"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"OUT"})";
      const std::string in =
          R"({"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"IN"})";
      auto endpoint = [&](std::string key) {
        key.pop_back();
        return key +
               ",\"vertex_count\":100,\"edge_count\":200,\"nonzero_vertex_"
               "count\":100}";
      };
      stats += ",\"degree_statistics\":{\"version\":1,\"endpoints\":[" +
               endpoint(out) + "," + endpoint(in) +
               "],\"pairs\":[{\"first\":" + out + ",\"second\":" + out +
               ",\"degree_product_sum\":400,\"present_first_degree_second_"
               "sum\":200,\"positive_both_count\":100},"
               "{\"first\":" +
               in + ",\"second\":" + in +
               ",\"degree_product_sum\":400,\"present_first_degree_second_"
               "sum\":200,\"positive_both_count\":100}]}";
    }
    metadata->updateStats(stats + "}");
  }

  ExecutionCostEstimate preparedCost(const std::string& query,
                                     ExecutionCostOptions options = {},
                                     bool useStats = true) {
    auto prepared = context->prepare(query);
    if (!prepared->isSuccess())
      throw std::runtime_error(prepared->getErrorMessage());
    return estimateExecutionCost(*prepared->logicalPlan,
                                 useStats ? context.get() : nullptr, options);
  }

  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
  std::map<std::string, std::shared_ptr<NodeExpression>> nodes;
  std::map<std::string, std::shared_ptr<RelExpression>> rels;
  std::shared_ptr<Expression> truth;
};

TEST_F(ExecutionCostPhysicalColumns, ScopePreservesPropertyAndOwnerIdentity) {
  const auto property = nodes.at("a")->getPropertyExpression("x");
  const auto unrelated = nodes.at("b")->getPropertyExpression("x");
  const auto originalName = property->getUniqueName();
  Schema scope;
  EXPECT_FALSE(scope.isExpressionInScope(*property));
  const auto group = scope.createGroup();
  scope.insertToGroupAndScope(property, group);
  EXPECT_TRUE(scope.isExpressionInScope(*property));
  EXPECT_FALSE(scope.isExpressionInScope(*unrelated));
  scope.insertToGroupAndScope(nodes.at("b"), group);
  EXPECT_TRUE(scope.isExpressionInScope(*unrelated));
  EXPECT_TRUE(scope.isExpressionInScope(*nodes.at("b")->getInternalID()));
  EXPECT_FALSE(scope.isExpressionInScope(*nodes.at("c")->getPropertyExpression("x")));
  EXPECT_EQ(property->getUniqueName(), originalName);
}

TEST_F(ExecutionCostPhysicalColumns, ScopeRetainsAliasedPatternInternalIdentity) {
  const auto original = nodes.at("a");
  auto alias = std::make_shared<NodeExpression>(original->getDataType().copy(),
      "test_scope_alias", "alias", original->getEntries());
  alias->setInternalID(original->getInternalID()->copy());
  Schema scope;
  scope.insertToGroupAndScope(alias, scope.createGroup());
  EXPECT_TRUE(scope.isExpressionInScope(*alias));
  EXPECT_TRUE(scope.isExpressionInScope(*original->getInternalID()));
  EXPECT_FALSE(scope.isExpressionInScope(*nodes.at("b")->getInternalID()));
  EXPECT_FALSE(scope.isExpressionInScope(*original->getPropertyExpression("x")));
}

TEST_F(ExecutionCostPhysicalColumns, ScopeNameReadsObserveRenamesAndRetainValueSnapshots) {
  const auto owner = nodes.at("a");
  const auto property = owner->getPropertyExpression("x");
  const auto previousProperty = property->copy();
  const auto previousName = owner->getUniqueName();
  Schema scope;
  scope.createGroup();
  scope.insertToGroupAndScope(owner, scope.createGroup());
  ASSERT_TRUE(scope.isExpressionInScope(*property));
  EXPECT_EQ(scope.getGroupPos(*owner), 1u);
  owner->setUniqueName("scope_owner_renamed_after_schema_insertion");
  EXPECT_FALSE(scope.isExpressionInScope(*property));
  EXPECT_EQ(scope.getGroupPos(*owner), 0u);  // Existing missing-name default.
  EXPECT_EQ(scope.getGroupPos(previousName), 1u);
  EXPECT_NE(previousName, owner->getUniqueName());  // Public value getter remains a snapshot.
  property->cast<binder::PropertyExpression>().setUniqueVarName(owner->getUniqueName());
  EXPECT_TRUE(scope.isExpressionInScope(*property));
  EXPECT_FALSE(scope.isExpressionInScope(*previousProperty));
  EXPECT_TRUE(scope.isExpressionInScope(*owner->getInternalID()));
}

TEST_F(ExecutionCostPhysicalColumns, ScopeGroupingPreservesOrderDuplicatesAndLiveNames) {
  Schema scope;
  EXPECT_TRUE(scope.getExpressionsInScopeByGroup().empty());
  for (size_t i = 0; i < 3; ++i) scope.createGroup();
  const auto a = nodes.at("a")->getPropertyExpression("x");
  const auto b = nodes.at("b")->getPropertyExpression("x");
  const auto c = nodes.at("c")->getPropertyExpression("x");
  const auto orphan = nodes.at("c")->getPropertyExpression("name");
  scope.insertToGroupAndScope(a, 2);
  scope.insertToGroupAndScope(b, 0);
  scope.insertToGroupAndScope(c, 2);
  scope.insertToGroupAndScope(a, 1);  // First name mapping wins, both occurrences survive.
  scope.insertToScope(orphan, 99);   // Not visited by the old valid-group loop.
  const auto before = scope.getExpressionsInScopeByGroup();
  ASSERT_EQ(before.size(), 3u);
  EXPECT_EQ(before[0], (expression_vector{b}));
  EXPECT_TRUE(before[1].empty());
  EXPECT_EQ(before[2], (expression_vector{a, c, a}));
  for (size_t i = 0; i < before.size(); ++i)
    EXPECT_EQ(before[i], scope.getExpressionsInScope(i));
  c->setUniqueName("scope_property_renamed_after_group_insertion");
  const auto renamed = scope.getExpressionsInScopeByGroup();
  EXPECT_EQ(renamed[0], (expression_vector{b, c}));
  EXPECT_TRUE(renamed[1].empty());
  EXPECT_EQ(renamed[2], (expression_vector{a, a}));
  for (size_t i = 0; i < renamed.size(); ++i)
    EXPECT_EQ(renamed[i], scope.getExpressionsInScope(i));
  const auto copy = scope.copy();
  scope.clearExpressionsInScope();
  for (const auto& group : scope.getExpressionsInScopeByGroup()) EXPECT_TRUE(group.empty());
  EXPECT_EQ(copy->getExpressionsInScopeByGroup(), renamed);
}

TEST_F(ExecutionCostPhysicalColumns, HashJoinGroupingRetainsKeyPayloadOrderAndMultipliers) {
  const auto probeKey = nodes.at("a")->getInternalID();
  const auto buildKey = nodes.at("b")->getInternalID();
  const auto keyPayload = nodes.at("b")->getPropertyExpression("x");
  const auto flatPayload = nodes.at("a")->getPropertyExpression("x");
  const auto firstPayload = nodes.at("c")->getPropertyExpression("name");
  const auto secondPayload = nodes.at("c")->getPropertyExpression("x");
  auto probe = scan();
  auto build = scan();
  probe->computeFactorizedSchema();
  build->computeFactorizedSchema();
  auto* probeSchema = probe->getSchema();
  probeSchema->clear();
  probeSchema->insertToGroupAndScope(probeKey, probeSchema->createGroup());
  auto* buildSchema = build->getSchema();
  buildSchema->clear();
  for (size_t i = 0; i < 3; ++i) buildSchema->createGroup();
  buildSchema->setGroupAsSingleState(0);
  buildSchema->getGroup(2)->setMultiplier(7);
  buildSchema->insertToGroupAndScope(firstPayload, 2);
  buildSchema->insertToGroupAndScope(keyPayload, 1);
  buildSchema->insertToGroupAndScope(flatPayload, 0);
  buildSchema->insertToGroupAndScope(buildKey, 1);
  buildSchema->insertToGroupAndScope(secondPayload, 2);
  const auto originalBuild = buildSchema->getExpressionsInScope();
  for (const auto type : {common::JoinType::INNER, common::JoinType::LEFT, common::JoinType::COUNT}) {
    SCOPED_TRACE(static_cast<int>(type));
    LogicalHashJoin join({{probeKey, buildKey}}, type, nullptr, probe, build);
    join.computeFactorizedSchema();
    const auto* result = join.getSchema();
    ASSERT_EQ(result->getNumGroups(), 3u);
    EXPECT_EQ(result->getExpressionsInScope(),
        (expression_vector{probeKey, keyPayload, buildKey, flatPayload, firstPayload, secondPayload}));
    EXPECT_EQ(result->getExpressionsInScope(0), (expression_vector{probeKey, keyPayload, buildKey}));
    EXPECT_EQ(result->getExpressionsInScope(1), (expression_vector{flatPayload}));
    EXPECT_EQ(result->getExpressionsInScope(2), (expression_vector{firstPayload, secondPayload}));
    EXPECT_TRUE(result->getGroup(1)->isSingleState());
    EXPECT_EQ(result->getGroup(2)->getMultiplier(), 7);
    EXPECT_EQ(buildSchema->getExpressionsInScope(), originalBuild);
    EXPECT_EQ(probeSchema->getExpressionsInScope(), (expression_vector{probeKey}));
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       ScanPropertiesAreLazyGraphReadsNotContextColumns) {
  const auto plain = estimate(filter(scan()));
  const auto annotated =
      estimate(filter(scan({nodes.at("a")->getPropertyExpression("x")})));
  EXPECT_EQ(plain.work, annotated.work);
  EXPECT_EQ(lastWork(plain, "FILTER"), lastWork(annotated, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       EveryRetainedVertexIsCopiedAtTheNextExpansion) {
  const auto one = estimate(extend(scan(), "a", "b", "e"));
  const auto two =
      estimate(extend(extend(scan(), "a", "b", "e"), "b", "c", "f"));
  // Identical input/output cardinalities and edge access; only the retained
  // source payload differs. Counting merely one newly emitted vertex fails.
  EXPECT_GT(lastWork(two, "EXTEND"), lastWork(one, "EXTEND"));
}

TEST_F(ExecutionCostPhysicalColumns,
       EmptyProjectionDoesNotDiscardPhysicalColumns) {
  const auto graph = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
  const auto plain = estimate(filter(graph));
  const auto empty = estimate(filter(projection(graph, {})));
  EXPECT_EQ(lastWork(empty, "PROJECTION"), 0u);
  EXPECT_EQ(lastWork(plain, "FILTER"), lastWork(empty, "FILTER"));
  EXPECT_EQ(plain.work, empty.work);
}

TEST_F(ExecutionCostPhysicalColumns,
       AppendingAValueRetainsTheInputVertexColumn) {
  auto value = nodes.at("a")->getPropertyExpression("x");
  const auto replace = estimate(filter(projection(scan(), {value}, false)));
  const auto append = estimate(filter(projection(scan(), {value}, true)));
  EXPECT_EQ(lastWork(replace, "PROJECTION"), lastWork(append, "PROJECTION"));
  EXPECT_GT(lastWork(append, "FILTER"), lastWork(replace, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       ComputedValueIsCarriedThroughFollowingExpansion) {
  auto value = nodes.at("a")->getPropertyExpression("x");
  const auto plain = estimate(extend(scan(), "a", "b", "e"));
  const auto withValue =
      estimate(extend(projection(scan(), {value}, true), "a", "b", "e"));
  EXPECT_GT(lastWork(withValue, "EXTEND"), lastWork(plain, "EXTEND"));
}

TEST_F(ExecutionCostPhysicalColumns,
       DuplicateProjectionIdentityIsComputedAndStoredOnce) {
  auto value = nodes.at("a")->getPropertyExpression("x");
  const auto once = estimate(filter(projection(scan(), {value})));
  const auto twice = estimate(filter(projection(scan(), {value, value})));
  EXPECT_EQ(once.work, twice.work);
  EXPECT_EQ(lastWork(once, "PROJECTION"), lastWork(twice, "PROJECTION"));
  EXPECT_EQ(lastWork(once, "FILTER"), lastWork(twice, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       ReprojectingAMaterializedValueDoesNotRereadTheGraph) {
  auto value = nodes.at("a")->getPropertyExpression("x");
  auto first = projection(scan(), {value});
  const auto once = estimate(first);
  const auto twice = estimate(projection(first, {value}));
  EXPECT_EQ(lastWork(twice, "PROJECTION"), 0u);
  EXPECT_EQ(once.work, twice.work);
}

TEST_F(ExecutionCostPhysicalColumns,
       GetVAddsOneVertexAfterTheMaterializedEdge) {
  auto edge = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
  auto getv = std::make_shared<LogicalGetV>(
      nodes.at("b")->getInternalID(), nodes.at("b")->getTableIDs(),
      expression_vector{}, GetVOpt::END, rels.at("e"), edge,
      std::make_unique<Schema>(), kRows);
  const auto before = estimate(filter(edge));
  const auto after = estimate(filter(getv));
  EXPECT_GT(lastWork(after, "FILTER"), lastWork(before, "FILTER"));
  EXPECT_GT(lastWork(after, "GET_V"), 0u);
  // An identity projection changes neither payload width nor the row count.
  const auto identity = estimate(
      filter(projection(getv, {nodes.at("a"), rels.at("e"), nodes.at("b")})));
  EXPECT_EQ(lastWork(identity, "FILTER"), lastWork(after, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       FilterCopiesOnlyAcceptedRowsButVisitsAllInputs) {
  auto input = extend(scan(), "a", "b", "e");
  const auto none = estimate(filter(input, 0));
  const auto half = estimate(filter(input, kRows / 2));
  const auto all = estimate(filter(input, kRows));
  const auto zeroWork = lastWork(none, "FILTER");
  const auto halfWork = lastWork(half, "FILTER");
  const auto allWork = lastWork(all, "FILTER");
  EXPECT_GT(zeroWork, 0u);  // Predicate evaluation still visits every input.
  EXPECT_GT(halfWork, zeroWork);
  EXPECT_EQ(allWork - zeroWork, 2 * (halfWork - zeroWork));
}

TEST_F(ExecutionCostPhysicalColumns,
       GlobalCountPaysForGroupingAndSumAlsoTraversesItsInput) {
  auto count = std::make_shared<LogicalAggregate>(
      expression_vector{}, expression_vector{aggregate("COUNT_STAR")}, scan());
  count->setCardinality(1);
  auto sum = std::make_shared<LogicalAggregate>(
      expression_vector{}, expression_vector{aggregate("SUM")},
      projection(scan(), {nodes.at("a")->getPropertyExpression("x")}));
  sum->setCardinality(1);
  const auto countWork = lastWork(estimate(count), "AGGREGATE");
  const auto sumWork = lastWork(estimate(sum), "AGGREGATE");
  EXPECT_GT(countWork, kRows + 1);  // Empty-key GKey construction is not free.
  EXPECT_GT(sumWork,
            countWork);  // SUM additionally reads and reduces N values.
}

TEST_F(ExecutionCostPhysicalColumns,
       InternalIdIsAComputedValueSeparateFromTheVertex) {
  auto node = nodes.at("a");
  const auto identity = estimate(projection(scan(), {node}));
  const auto id = estimate(projection(scan(), {node->getInternalID()}));
  EXPECT_EQ(lastWork(identity, "PROJECTION"), 0u);
  EXPECT_GT(lastWork(id, "PROJECTION"), 0u);

  auto withId = projection(scan(), {node->getInternalID()}, true);
  const auto materialized = estimate(withId);
  const auto reused =
      estimate(projection(withId, {node->getInternalID()}, true));
  EXPECT_EQ(lastWork(reused, "PROJECTION"), 0u);
  EXPECT_EQ(reused.work, materialized.work);
  // Appending ID(n) emits an integer vector while keeping the vertex vector.
  EXPECT_GT(lastWork(estimate(filter(withId)), "FILTER"),
            lastWork(estimate(filter(scan())), "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       AliasMapRenamesAndReplacesThePhysicalColumns) {
  auto source = nodes.at("a")->getPropertyExpression("x");
  auto destination = nodes.at("b")->getPropertyExpression("x");
  auto input = projection(scan(), {source}, true);
  auto mapping = std::make_shared<LogicalAliasMap>(
      expression_vector{source}, expression_vector{destination}, input);
  mapping->setCardinality(kRows);
  const auto mapped = estimate(mapping);
  const auto reused = estimate(projection(mapping, {destination}));
  EXPECT_EQ(lastWork(mapped, "ALIAS_MAP"), 0u);
  EXPECT_EQ(lastWork(reused, "PROJECTION"), 0u);
  EXPECT_EQ(mapped.work, reused.work);
  // The physical map is a replacing projection: the original node disappears,
  // and the destination contains the already materialized scalar source.
  EXPECT_EQ(lastWork(estimate(filter(mapping)), "FILTER"),
            lastWork(estimate(filter(projection(scan(), {source}))), "FILTER"));
  EXPECT_LT(lastWork(estimate(filter(mapping)), "FILTER"),
            lastWork(estimate(filter(input)), "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns, AliasMapMaterializesItsUnevaluatedSource) {
  auto source = nodes.at("a")->getPropertyExpression("x");
  auto destination = nodes.at("b")->getPropertyExpression("x");
  auto mapping = std::make_shared<LogicalAliasMap>(
      expression_vector{source}, expression_vector{destination}, scan());
  mapping->setCardinality(kRows);
  const auto mapped = estimate(mapping);
  EXPECT_GT(lastWork(mapped, "ALIAS_MAP"), 0u);
  EXPECT_EQ(
      lastWork(estimate(projection(mapping, {destination})), "PROJECTION"), 0u);
}

TEST_F(ExecutionCostPhysicalColumns, EmptyAliasMapKeepsThePhysicalColumns) {
  auto input = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
  auto mapping = std::make_shared<LogicalAliasMap>(expression_vector{},
                                                   expression_vector{}, input);
  mapping->setCardinality(kRows);
  const auto plain = estimate(filter(input));
  const auto empty = estimate(filter(mapping));
  EXPECT_EQ(lastWork(empty, "ALIAS_MAP"), 0u);
  EXPECT_EQ(plain.work, empty.work);
}

TEST_F(ExecutionCostPhysicalColumns, KnownEmptyScanStatisticsHaveZeroWork) {
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"V","count":0}],
    "edge_type_statistics":[]
  })json"));
  auto input = scan();
  input->setCardinality(0);
  LogicalPlan plan;
  plan.setLastOperator(input);
  const auto cost = estimateExecutionCost(plan, context.get());
  EXPECT_TRUE(cost.supported) << cost.reason;
  EXPECT_EQ(cost.work, 0u);
  ASSERT_EQ(cost.operators.size(), 1u);
  EXPECT_EQ(cost.operators.front().outputRows, 0u);
}

TEST_F(ExecutionCostPhysicalColumns,
       MissingStatisticsAreNotAnObservedEmptyScan) {
  auto input = scan();
  input->setCardinality(0);
  LogicalPlan plan;
  plan.setLastOperator(input);
  const auto cost = estimateExecutionCost(plan, context.get());
  EXPECT_FALSE(cost.supported);
  EXPECT_NE(cost.reason.find("unavailable scan cardinality statistics"),
            std::string::npos);
}

TEST_F(ExecutionCostPhysicalColumns,
       GlobalCountEmitsOneValueForAKnownEmptyInput) {
  auto countExpression = aggregate("COUNT_STAR");
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"V","count":0}],
    "edge_type_statistics":[]
  })json"));
  auto input = scan();
  input->setCardinality(0);
  auto count = std::make_shared<LogicalAggregate>(
      expression_vector{}, expression_vector{countExpression}, input);
  count->setCardinality(1);
  LogicalPlan plan;
  plan.setLastOperator(count);
  const auto cost = estimateExecutionCost(plan, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  EXPECT_EQ(lastWork(cost, "SCAN_NODE_TABLE"), 0u);
  EXPECT_GT(lastWork(cost, "AGGREGATE"), 0u);
  EXPECT_EQ(cost.operators.back().inputRows, 0u);
  EXPECT_EQ(cost.operators.back().outputRows, 1u);
}

TEST_F(ExecutionCostPhysicalColumns,
       GroupingCopiesEachRetainedKeyForEveryOutputGroup) {
  auto key = nodes.at("a")->getPropertyExpression("x");
  auto countExpression = aggregate("COUNT_STAR");
  auto input = projection(scan(), {key});
  auto few = std::make_shared<LogicalAggregate>(
      expression_vector{key}, expression_vector{countExpression}, input);
  auto many = std::make_shared<LogicalAggregate>(
      expression_vector{key}, expression_vector{countExpression}, input);
  few->setCardinality(10);
  many->setCardinality(20);
  const auto fewWork = lastWork(estimate(few), "AGGREGATE");
  const auto manyWork = lastWork(estimate(many), "AGGREGATE");
  // Inputs and reduction work are identical. Extra groups must copy their keys
  // as well as emit the one-word COUNT result; result writes alone cost 10.
  EXPECT_GT(manyWork - fewWork, 10u);
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctVisitsAllInputsAndCopiesOnlySurvivingKeys) {
  auto key = nodes.at("a")->getPropertyExpression("x");
  auto input = projection(scan(), {key});
  auto few = std::make_shared<LogicalDistinct>(expression_vector{key}, input);
  auto many = std::make_shared<LogicalDistinct>(expression_vector{key}, input);
  few->setCardinality(10);
  many->setCardinality(20);
  const auto fewCost = estimate(few);
  const auto manyCost = estimate(many);
  EXPECT_EQ(fewCost.operators.back().inputRows, kRows);
  EXPECT_EQ(fewCost.operators.back().outputRows, 10u);
  EXPECT_GT(lastWork(fewCost, "DISTINCT"), kRows);
  EXPECT_GT(lastWork(manyCost, "DISTINCT"), lastWork(fewCost, "DISTINCT"));
  auto duplicate =
      std::make_shared<LogicalDistinct>(expression_vector{key, key}, input);
  duplicate->setCardinality(10);
  EXPECT_EQ(estimate(duplicate).work, fewCost.work);
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctRemovesNonKeyColumnsFromFollowingShuffle) {
  auto a = nodes.at("a"), b = nodes.at("b");
  auto input = extend(scan(), "a", "b", "e");
  auto distinct =
      std::make_shared<LogicalDistinct>(expression_vector{a}, input);
  distinct->setCardinality(kRows);
  auto projectionOnly = projection(input, {a});
  EXPECT_EQ(lastWork(estimate(filter(distinct)), "FILTER"),
            lastWork(estimate(filter(projectionOnly)), "FILTER"));
  auto twoKeys =
      std::make_shared<LogicalDistinct>(expression_vector{a, b}, input);
  twoKeys->setCardinality(kRows);
  EXPECT_GT(lastWork(estimate(twoKeys), "DISTINCT"),
            lastWork(estimate(distinct), "DISTINCT"));
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctWithNoKeysUsesTheExecutorIdentityPath) {
  auto input = extend(scan(), "a", "b", "e");
  auto distinct = std::make_shared<LogicalDistinct>(expression_vector{}, input);
  distinct->setCardinality(1);
  EXPECT_EQ(estimate(distinct).operators.back().outputRows, kRows);
  EXPECT_EQ(estimate(distinct).work, estimate(input).work);
  EXPECT_EQ(lastWork(estimate(filter(distinct)), "FILTER"),
            lastWork(estimate(filter(input)), "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctCapsCorrelatedIdentityWithoutDiscountingInputVisits) {
  sourceStats(100, 1000);
  // This is the physical pre-query shape of OPTIONAL expansion: the RHS
  // receives all 1,000 repeated outer bindings, then deduplicates its anchor.
  // Test both a mandatory anchor and one with a possible NULL identity.
  for (const bool nullable : {false, true}) {
    SCOPED_TRACE(nullable);
    auto outer = extend(scan(), "a", "b", "e");
    outer->setCardinality(1000);
    outer->cast<LogicalExtend>().setOptional(nullable);
    auto input = std::make_shared<LogicalExpressionsScan>(
        expression_vector{nodes.at("b")->getInternalID()});
    input->setCardinality(1);  // Correlation placeholder, not actual rows.
    auto distinct = std::make_shared<LogicalDistinct>(
        expression_vector{nodes.at("b")}, input);
    distinct->setCardinality(1);
    auto expanded = extend(distinct, "b", "c", "f");
    expanded->setCardinality(2);
    const auto key = nodes.at("b")->getInternalID();
    auto joined = std::make_shared<LogicalHashJoin>(
        std::vector<join_condition_t>{{key, key}}, common::JoinType::LEFT,
        nullptr, outer, expanded, 1000);
    joined->setPreQuery(true);
    LogicalPlan plan;
    plan.setLastOperator(joined);
    const auto cost = estimateExecutionCost(plan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    size_t scans = 0, dedups = 0, expansions = 0;
    for (const auto& op : cost.operators) {
      if (op.type == "EXPRESSIONS_SCAN") {
        ++scans;
        EXPECT_EQ(op.outputRows, 1000u);
      } else if (op.type == "DISTINCT") {
        ++dedups;
        EXPECT_EQ(op.inputRows, 1000u);
        EXPECT_EQ(op.outputRows, nullable ? 101u : 100u);
        EXPECT_GE(op.localWork, 1000u * 4u);  // Every input is hashed/probed.
      } else if (op.type == "EXTEND" && ++expansions == 2) {
        EXPECT_EQ(op.inputRows, nullable ? 101u : 100u);
        EXPECT_EQ(op.outputRows, nullable ? 202u : 200u);
      }
    }
    EXPECT_EQ(scans, 1u);
    EXPECT_EQ(dedups, 1u);
    EXPECT_EQ(expansions, 2u);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctPropertiesShareOwnerDomainWithoutAssumingPropertyUniqueness) {
  sourceStats(100, 1000);
  // Neither x nor name is unique. Their joint values are nevertheless
  // determined by b's identity, so multiple property keys share one bound.
  for (const auto& keys : {std::string("b.x"), std::string("b.x,b.name"),
                           std::string("b,b.x,b.name")}) {
    SCOPED_TRACE(keys);
    const auto cost = preparedCost(
        "MATCH (a:V)-[:E]->(b:V) RETURN DISTINCT " + keys);
    ASSERT_TRUE(cost.supported) << cost.reason;
    size_t dedups = 0;
    for (const auto& op : cost.operators) {
      if (op.type != "DISTINCT") continue;
      ++dedups;
      EXPECT_GT(op.inputRows, 100u);
      EXPECT_EQ(op.outputRows, 100u);
    }
    EXPECT_EQ(dedups, 1u);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctIndependentBindingsRetainTheirProductDomain) {
  sourceStats(100, 1000);
  // Equal table labels and nonunique properties never identify independent
  // bindings. Capping (a.x,b.x) to a single V domain would lose possible pairs.
  for (const auto& keys : {std::string("a,b"), std::string("a.x,b.x")}) {
    SCOPED_TRACE(keys);
    const auto cost = preparedCost(
        "MATCH (a:V), (b:V) RETURN DISTINCT " + keys);
    ASSERT_TRUE(cost.supported) << cost.reason;
    size_t dedups = 0;
    for (const auto& op : cost.operators) {
      if (op.type != "DISTINCT") continue;
      ++dedups;
      EXPECT_EQ(op.inputRows, 10000u);
      EXPECT_EQ(op.outputRows, 10000u);
    }
    EXPECT_EQ(dedups, 1u);
  }
}

// LDBC BI4 keeps a collected node list as a DISTINCT key. Its length is
// tracked from COLLECT, so the dedup hashes a bounded encoded Value; a longer
// list costs more. A list of unknown length remains unsupported.
TEST_F(ExecutionCostPhysicalColumns, DistinctCollectedListKeyUsesTrackedLength) {
  sourceStats(100, 1000);
  const auto cost = preparedCost(
      "MATCH (a:V) WITH collect(a) AS xs UNWIND xs AS y "
      "MATCH (y)-[:E]->(b:V) WITH DISTINCT xs, b RETURN count(*)");
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t dedups = 0;
  for (const auto& op : cost.operators)
    if (op.type == "DISTINCT") ++dedups;
  EXPECT_EQ(dedups, 1u);
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctUnknownFunctionDoesNotInventAFunctionalDependency) {
  sourceStats(100, 1000);
  // Power is not in the estimator's proven deterministic-dependency set.
  // Even a numeric expression of a known binding must retain an unknown
  // population until that function has an explicit dependency contract.
  const auto cost = preparedCost(
      "MATCH (a:V)-[:E]->(b:V) RETURN DISTINCT b.x^2");
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t dedups = 0;
  for (const auto& op : cost.operators) {
    if (op.type != "DISTINCT") continue;
    ++dedups;
    EXPECT_GT(op.inputRows, 100u);
    EXPECT_EQ(op.outputRows, op.inputRows);
  }
  EXPECT_EQ(dedups, 1u);
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctKnownScalarAndEmptyInputKeepFiniteBounds) {
  sourceStats(100, 1000);
  const auto cost = preparedCost(
      "MATCH (a:V)-[:E]->(b:V) RETURN DISTINCT b.x+1,abs(b.x)");
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t dedups = 0;
  for (const auto& op : cost.operators) {
    if (op.type != "DISTINCT") continue;
    ++dedups;
    EXPECT_GT(op.inputRows, 100u);
    EXPECT_EQ(op.outputRows, 100u);
  }
  EXPECT_EQ(dedups, 1u);
  sourceStats(0, 0);
  const auto empty = preparedCost("MATCH (a:V) RETURN DISTINCT a");
  ASSERT_TRUE(empty.supported) << empty.reason;
  for (const auto& op : empty.operators) {
    if (op.type == "DISTINCT") {
      EXPECT_EQ(op.outputRows, 0u);
    }
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctWithNoKeysRetainsContextRowsWithStatistics) {
  sourceStats(100, 1000);
  auto input = extend(scan(), "a", "b", "e");
  input->setCardinality(1000);
  auto distinct = std::make_shared<LogicalDistinct>(expression_vector{}, input);
  distinct->setCardinality(1);
  LogicalPlan plan;
  plan.setLastOperator(distinct);
  const auto cost = estimateExecutionCost(plan, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  EXPECT_EQ(cost.operators.back().outputRows, 1000u);
  EXPECT_EQ(cost.operators.back().localWork, 0u);
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctUnionDoesNotReuseOneBranchConstantDependency) {
  sourceStats();
  for (const auto& second : {std::string("1"), std::string("2")}) {
    SCOPED_TRACE(second);
    const auto cost = preparedCost("RETURN 1 AS x UNION RETURN " + second +
                                   " AS x");
    ASSERT_TRUE(cost.supported) << cost.reason;
    size_t dedups = 0;
    for (const auto& op : cost.operators) {
      if (op.type != "DISTINCT") continue;
      ++dedups;
      EXPECT_EQ(op.inputRows, 2u);
      // Do not assume that aligned output aliases have the first branch's
      // value. Without a cross-branch equality proof even identical literals
      // may retain this conservative bound; unequal literals require it.
      EXPECT_EQ(op.outputRows, 2u);
    }
    EXPECT_EQ(dedups, 1u);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctLeftJoinScalarIncludesTheUnmatchedNullValue) {
  sourceStats();
  for (const auto joinType : {common::JoinType::LEFT, common::JoinType::INNER}) {
    auto probe = scan();
    probe->setCardinality(2);
    auto build = std::make_shared<LogicalScanNodeTable>(
        nodes.at("b")->getInternalID(), nodes.at("b")->getTableIDs(),
        expression_vector{}, 1);
    auto marker = std::make_shared<binder::LiteralExpression>(
        common::Value(int64_t{1}), "rhs_marker");
    auto values = projection(build, {nodes.at("b"), marker});
    values->setCardinality(1);
    auto joined = std::make_shared<LogicalHashJoin>(
        std::vector<join_condition_t>{{nodes.at("a")->getInternalID(),
                                      nodes.at("b")->getInternalID()}},
        joinType, nullptr, probe, values, 2);
    auto distinct = std::make_shared<LogicalDistinct>(
        expression_vector{marker}, joined);
    distinct->setCardinality(2);
    LogicalPlan plan;
    plan.setLastOperator(distinct);
    const auto cost = estimateExecutionCost(plan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    // One probe identity may match and one may not. An RHS constant then
    // has {1,NULL}, although it had an empty dependency set before the join.
    EXPECT_EQ(cost.operators.back().outputRows,
              joinType == common::JoinType::LEFT ? 2u : 1u);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctNestedLeftJoinAddsNullAfterRowClippedNullableDomain) {
  sourceStats();
  for (const bool useUnion : {false, true}) {
    SCOPED_TRACE(useUnion);
    auto oneOptionalRow = [&]() -> Op {
      auto input = std::make_shared<LogicalScanNodeTable>(
          nodes.at("b")->getInternalID(), nodes.at("b")->getTableIDs(),
          expression_vector{}, 1);
      auto output = extend(input, "b", "c", "f");
      output->setCardinality(1);
      output->cast<LogicalExtend>().setOptional(true);
      return output;
    };
    Op build = oneOptionalRow();
    const auto rightRows = useUnion ? 2u : 1u;
    if (useUnion) {
      build = std::make_shared<LogicalUnion>(
          expression_vector{nodes.at("b"), nodes.at("c")},
          std::vector<Op>{build, oneOptionalRow()});
      build->setCardinality(rightRows);
    }
    auto probe = scan();
    probe->setCardinality(rightRows + 1);
    auto joined = std::make_shared<LogicalHashJoin>(
        std::vector<join_condition_t>{{nodes.at("a")->getInternalID(),
                                      nodes.at("b")->getInternalID()}},
        common::JoinType::LEFT, nullptr, probe, build, rightRows + 1);
    auto distinct = std::make_shared<LogicalDistinct>(
        expression_vector{nodes.at("c")}, joined);
    distinct->setCardinality(rightRows + 1);
    LogicalPlan plan;
    plan.setLastOperator(distinct);
    const auto cost = estimateExecutionCost(plan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    // The inner optional rows may all be non-NULL. Its may-null flag does not
    // prove that a row-clipped domain already reserved a distinct NULL value.
    // An unmatched outer row can add one, also after UNION joins such inputs.
    EXPECT_EQ(cost.operators.back().inputRows, rightRows + 1);
    EXPECT_EQ(cost.operators.back().outputRows, rightRows + 1);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctNullableRelAliasUnionPreservesGetVNullDomain) {
  sourceStats(100, 200);
  for (const bool aliasAndUnion : {false, true}) {
    SCOPED_TRACE(aliasAndUnion);
    auto optionalEdges = [&]() -> Op {
      auto edges = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
      edges->setCardinality(500);
      edges->cast<LogicalExtend>().setOptional(true);
      if (!aliasAndUnion) return edges;
      auto alias = std::make_shared<LogicalAliasMap>(
          expression_vector{rels.at("e")}, expression_vector{rels.at("f")},
          edges);
      alias->setCardinality(500);
      return alias;
    };
    Op input = optionalEdges();
    if (aliasAndUnion) {
      input = std::make_shared<LogicalUnion>(
          expression_vector{rels.at("f")},
          std::vector<Op>{input, optionalEdges()});
      input->setCardinality(1000);
    }
    const auto node = nodes.at(aliasAndUnion ? "c" : "b");
    auto endpoint = std::make_shared<LogicalGetV>(
        node->getInternalID(), node->getTableIDs(), expression_vector{},
        GetVOpt::END, rels.at(aliasAndUnion ? "f" : "e"), input,
        std::make_unique<Schema>(), input->getCardinality());
    auto distinct = std::make_shared<LogicalDistinct>(
        expression_vector{node}, endpoint);
    distinct->setCardinality(endpoint->getCardinality());
    LogicalPlan plan;
    plan.setLastOperator(distinct);
    const auto cost = estimateExecutionCost(plan, context.get());
    ASSERT_TRUE(cost.supported) << cost.reason;
    // NULL relationships yield a NULL endpoint. Alias alignment and UNION
    // must preserve this possibility without claiming a reserved domain slot.
    EXPECT_EQ(cost.operators.back().outputRows, 101u);
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       DistinctMultiLabelIdentityUsesAllTypedDomains) {
  main::MetadataManager source;
  source.updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: V
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: W
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: E
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: V, destination_vertex: V, relation: MANY_TO_MANY}
        - {source_vertex: V, destination_vertex: W, relation: MANY_TO_MANY}
)yaml"));
  source.updateStats(std::string(R"json({"vertex_type_statistics":[
    {"type_name":"V","count":100},{"type_name":"W","count":30}],
    "edge_type_statistics":[{"type_name":"E","vertex_type_pair_statistics":[
      {"source_vertex":"V","destination_vertex":"V","count":200},
      {"source_vertex":"V","destination_vertex":"W","count":300}]}]})json"));
  main::ClientContext typedContext(&source);
  auto prepared = typedContext.prepare(
      "MATCH (a:V)-[:E]->(b:V:W) RETURN DISTINCT b");
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  const auto cost = estimateExecutionCost(*prepared->logicalPlan, &typedContext);
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t dedups = 0;
  for (const auto& op : cost.operators) {
    if (op.type != "DISTINCT") continue;
    ++dedups;
    EXPECT_GT(op.inputRows, 130u);
    // Local vertex offsets may coincide across labels; (label, offset) is
    // the identity, so the two typed populations must be added, not merged.
    EXPECT_EQ(op.outputRows, 130u);
  }
  EXPECT_EQ(dedups, 1u);
  // UNION aliases both branches to one output identity. Its domains cannot
  // inherit only the first branch (V): W contributes 30 additional identities.
  auto unionPrepared = typedContext.prepare(
      "MATCH (a:V) RETURN a AS n UNION MATCH (b:W) RETURN b AS n");
  ASSERT_TRUE(unionPrepared->isSuccess()) << unionPrepared->getErrorMessage();
  const auto unionCost =
      estimateExecutionCost(*unionPrepared->logicalPlan, &typedContext);
  ASSERT_TRUE(unionCost.supported) << unionCost.reason;
  size_t unionDedups = 0;
  for (const auto& op : unionCost.operators) {
    if (op.type != "DISTINCT") continue;
    ++unionDedups;
    EXPECT_EQ(op.inputRows, 130u);
    EXPECT_EQ(op.outputRows, 130u);
  }
  EXPECT_EQ(unionDedups, 1u);
}

TEST_F(ExecutionCostPhysicalColumns,
       RejectedExpansionMatchesStillCostEdgeVisits) {
  auto fewerVisits = extend(scan(), "a", "b", "e");
  auto moreVisits = extend(scan(), "a", "b", "e");
  fewerVisits->cast<LogicalExtend>().setEstimatedUnfilteredCardinality(kRows);
  moreVisits->cast<LogicalExtend>().setEstimatedUnfilteredCardinality(10 *
                                                                      kRows);
  const auto few = estimate(fewerVisits);
  const auto many = estimate(moreVisits);
  // Identical accepted output and copied payload; only candidate edge visits
  // differ. Cardinality after an embedded predicate is insufficient to cost it.
  EXPECT_GT(lastWork(many, "EXTEND"), lastWork(few, "EXTEND"));
  EXPECT_EQ(many.operators.back().outputRows, few.operators.back().outputRows);
}

TEST_F(ExecutionCostPhysicalColumns,
       AnonymousHeadSurvivesFilterButNotTheNextExpansion) {
  const auto namedFilter = estimate(filter(scan()));
  const auto namedExpansion = estimate(extend(scan(), "a", "b", "e"));
  const auto onlyNeighbor = estimate(
      filter(projection(extend(scan(), "a", "b", "e"), {nodes.at("b")})));
  auto nodeId = nodes.at("a")->getInternalID();
  nodeId->cast<binder::PropertyExpression>().setRawVariableName("");
  auto input = std::make_shared<LogicalScanNodeTable>(
      nodeId, nodes.at("a")->getTableIDs(), expression_vector{}, kRows);
  input->computeFlatSchema();
  // Field trimming removed the unused binding from scope. With no downstream
  // reference or user alias, the executor keeps it only as Context::head.
  input->getSchema()->clearExpressionsInScope();
  LogicalPlan plan;
  plan.setLastOperator(input);
  gopt::GAliasManager aliases(plan);
  EXPECT_EQ(aliases.getAliasId(input->getAliasName()), gopt::DEFAULT_ALIAS_ID);
  const auto cost = estimateExecutionCost(plan);
  ASSERT_TRUE(cost.supported) << cost.reason;
  // Context::reshuffle preserves the untagged head, whereas
  // Context::set_with_reshuffle clears it before copying retained columns.
  EXPECT_EQ(lastWork(estimate(filter(input)), "FILTER"),
            lastWork(namedFilter, "FILTER"));
  auto expanded = extend(input, "a", "b", "e");
  plan.setLastOperator(expanded);
  gopt::GAliasManager expandedAliases(plan);
  ASSERT_EQ(expandedAliases.getAliasId(input->getAliasName()),
            gopt::DEFAULT_ALIAS_ID);
  EXPECT_LT(lastWork(estimate(expanded), "EXTEND"),
            lastWork(namedExpansion, "EXTEND"));
  EXPECT_EQ(lastWork(estimate(filter(expanded)), "FILTER"),
            lastWork(onlyNeighbor, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns,
       AnAnonymousBindingNeededDownstreamStillHasACostedColumn) {
  const auto namedExpansion = estimate(extend(scan(), "a", "b", "e"));
  auto nodeId = nodes.at("a")->getInternalID();
  nodeId->cast<binder::PropertyExpression>().setRawVariableName("");
  auto input = std::make_shared<LogicalScanNodeTable>(
      nodeId, nodes.at("a")->getTableIDs(), expression_vector{}, kRows);
  input->computeFlatSchema();
  input->getSchema()->clearExpressionsInScope();
  auto expanded = extend(input, "a", "b", "e");
  expanded->computeFlatSchema();
  auto projected = projection(expanded, {nodeId}, true);
  projected->computeFlatSchema();
  LogicalPlan plan;
  plan.setLastOperator(projected);
  gopt::GAliasManager aliases(plan);
  ASSERT_FALSE(input->getGAliasName().queryName.has_value());
  EXPECT_TRUE(aliases.hasValidAliasId(input->getAliasName()));
  const auto cost = estimateExecutionCost(plan);
  EXPECT_TRUE(cost.supported) << cost.reason;
  EXPECT_GT(lastWork(cost, "SCAN_NODE_TABLE"), 0u);
  EXPECT_GT(lastWork(cost, "PROJECTION"), 0u);
  // A downstream reference assigns a real alias despite the missing raw name.
  // The source vertex must therefore survive the expansion's reshuffle.
  EXPECT_EQ(lastWork(cost, "EXTEND"), lastWork(namedExpansion, "EXTEND"));
}

TEST_F(ExecutionCostPhysicalColumns,
       GetVDropsAnAnonymousEdgeHeadButRetainsANamedEdge) {
  auto original = rels.at("e");
  auto anonymous = std::make_shared<RelExpression>(
      original->getDataType().copy(), original->getUniqueName(), "",
      original->getEntries(), original->getSrcNode(), original->getDstNode(),
      original->getDirectionType(), original->getRelType());
  anonymous->setLeftNode(original->getLeftNode());
  anonymous->setRightNode(original->getRightNode());
  auto edge = std::make_shared<LogicalExtend>(
      nodes.at("a"), nodes.at("b"), anonymous, common::ExtendDirection::FWD,
      true, expression_vector{}, scan(), kRows);
  edge->setExtendOpt(ExtendOpt::EDGE);
  auto getv = std::make_shared<LogicalGetV>(
      nodes.at("b")->getInternalID(), nodes.at("b")->getTableIDs(),
      expression_vector{}, GetVOpt::END, anonymous, edge,
      std::make_unique<Schema>(), kRows);
  LogicalPlan plan;
  plan.setLastOperator(getv);
  gopt::GAliasManager aliases(plan);
  ASSERT_FALSE(edge->getGAliasName().queryName.has_value());
  ASSERT_EQ(aliases.getAliasId(edge->getAliasName()), gopt::DEFAULT_ALIAS_ID);

  auto namedEdge = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
  auto namedGetv = std::make_shared<LogicalGetV>(
      nodes.at("b")->getInternalID(), nodes.at("b")->getTableIDs(),
      expression_vector{}, GetVOpt::END, original, namedEdge,
      std::make_unique<Schema>(), kRows);
  const auto anonymousCost = estimate(filter(getv));
  const auto namedCost = estimate(filter(namedGetv));
  EXPECT_LT(lastWork(anonymousCost, "GET_V"), lastWork(namedCost, "GET_V"));
  EXPECT_LT(lastWork(anonymousCost, "FILTER"), lastWork(namedCost, "FILTER"));
  // Both surviving contexts contain only the source and destination vertices.
  const auto direct = estimate(filter(extend(scan(), "a", "b", "e")));
  EXPECT_EQ(lastWork(anonymousCost, "FILTER"), lastWork(direct, "FILTER"));
  // Appending an existing column is a physical no-op and preserves the
  // anonymous head. Appending a newly computed column replaces that head.
  const auto headOnly = estimate(filter(edge));
  const auto identity =
      estimate(filter(projection(edge, {nodes.at("a")}, true)));
  EXPECT_EQ(lastWork(headOnly, "FILTER"), lastWork(identity, "FILTER"));
  const auto computed = estimate(filter(projection(edge, {truth}, true)));
  EXPECT_LT(lastWork(computed, "FILTER"), lastWork(identity, "FILTER"));
}

TEST_F(ExecutionCostPhysicalColumns, SortVisitsAllInputsAndTopKIncludesSkip) {
  const auto key = nodes.at("a")->getPropertyExpression("x");
  auto input = projection(scan(), {key});
  auto full = std::make_shared<LogicalOrderBy>(expression_vector{key},
                                               std::vector<bool>{true}, input);
  auto top = std::make_shared<LogicalOrderBy>(expression_vector{key},
                                              std::vector<bool>{true}, input);
  top->setSkipNum(0);
  top->setLimitNum(1);
  auto skipped = std::make_shared<LogicalOrderBy>(
      expression_vector{key}, std::vector<bool>{true}, input);
  skipped->setSkipNum(50);
  skipped->setLimitNum(1);
  const auto fullCost = estimate(full), topCost = estimate(top),
             skipCost = estimate(skipped);
  EXPECT_EQ(fullCost.operators.back().outputRows, kRows);
  EXPECT_EQ(topCost.operators.back().inputRows, kRows);
  EXPECT_EQ(topCost.operators.back().outputRows, 1u);
  EXPECT_GT(lastWork(skipCost, "ORDER_BY"), lastWork(topCost, "ORDER_BY"));
  EXPECT_GT(lastWork(fullCost, "ORDER_BY"), lastWork(topCost, "ORDER_BY"));
}

TEST_F(ExecutionCostPhysicalColumns,
       StringDistinctChargesDeclaredPayloadBytes) {
  auto shortText = std::make_shared<binder::LiteralExpression>(
      common::Value(std::string("a")), "short_text");
  auto longText = std::make_shared<binder::LiteralExpression>(
      common::Value(std::string(80, 'a')), "long_text");
  auto shortDistinct = std::make_shared<LogicalDistinct>(
      expression_vector{shortText}, projection(scan(), {shortText}));
  auto longDistinct = std::make_shared<LogicalDistinct>(
      expression_vector{longText}, projection(scan(), {longText}));
  shortDistinct->setCardinality(1);
  longDistinct->setCardinality(1);
  EXPECT_GT(lastWork(estimate(longDistinct), "DISTINCT"),
            lastWork(estimate(shortDistinct), "DISTINCT"));
  sourceStats();
  const auto property = preparedCost("MATCH (a:V) RETURN DISTINCT a.name");
  ASSERT_TRUE(property.supported) << property.reason;
  EXPECT_FALSE(property.assumptions.empty());
}

TEST_F(ExecutionCostPhysicalColumns,
       CountDistinctAddsSetWorkForTypedValuesAndVertices) {
  sourceStats();
  for (const auto& operand : {"a.x", "a.name", "a"}) {
    const auto ordinary =
        preparedCost(std::string("MATCH (a:V) RETURN count(") + operand + ")");
    const auto distinct = preparedCost(
        std::string("MATCH (a:V) RETURN count(DISTINCT ") + operand + ")");
    ASSERT_TRUE(ordinary.supported) << ordinary.reason;
    ASSERT_TRUE(distinct.supported) << distinct.reason;
    EXPECT_GT(lastWork(distinct, "AGGREGATE"), lastWork(ordinary, "AGGREGATE"));
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       UnwindLiteralListsUseTheirActualElementCounts) {
  for (const auto& [expression, expected] :
       std::vector<std::pair<std::string, uint64_t>>{{"[1,2,3]", 3},
                                                     {"[]", 0}}) {
    const auto cost =
        preparedCost("UNWIND " + expression + " AS x RETURN x", {}, false);
    ASSERT_TRUE(cost.supported) << cost.reason;
    for (const auto& op : cost.operators) {
      if (op.type == "UNWIND") {
        EXPECT_EQ(op.outputRows, expected) << expression;
      }
    }
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       UnwindCollectRecoversPopulationAndEmptyInput) {
  sourceStats();
  auto cost = preparedCost(
      "MATCH (a:V) WITH collect(a) AS items UNWIND items AS item RETURN "
      "item.id");
  ASSERT_TRUE(cost.supported) << cost.reason;
  for (const auto& op : cost.operators) {
    if (op.type == "UNWIND") {
      EXPECT_EQ(op.outputRows, 100u);
    }
  }
  sourceStats(0, 0);
  cost = preparedCost(
      "MATCH (a:V) WITH collect(a) AS items UNWIND items AS item RETURN "
      "item.id");
  ASSERT_TRUE(cost.supported) << cost.reason;
  for (const auto& op : cost.operators) {
    if (op.type == "UNWIND") {
      EXPECT_EQ(op.outputRows, 0u);
    }
  }
}

TEST_F(ExecutionCostPhysicalColumns, UnknownListPopulationIsNotFree) {
  auto unknown = std::make_shared<binder::LiteralExpression>(
      common::Value(int64_t{1}), "not_a_list");
  auto unwind =
      std::make_shared<LogicalUnwind>(unknown, truth, nullptr, scan());
  LogicalPlan plan;
  plan.setLastOperator(unwind);
  const auto cost = estimateExecutionCost(plan);
  EXPECT_FALSE(cost.supported);
  EXPECT_NE(cost.reason.find("UNWIND list population"), std::string::npos);
  EXPECT_EQ(cost.work, std::numeric_limits<uint64_t>::max());
}

TEST_F(ExecutionCostPhysicalColumns,
       RecursiveWalkCostsAllLayersAndBothIncidences) {
  sourceStats();
  const auto one = preparedCost("MATCH (a:V)-[:E*1..1]->(b:V) RETURN count(*)");
  const auto three =
      preparedCost("MATCH (a:V)-[:E*1..3]->(b:V) RETURN count(*)");
  const auto both = preparedCost("MATCH (a:V)-[:E*1..3]-(b:V) RETURN count(*)");
  ASSERT_TRUE(one.supported) << one.reason;
  ASSERT_TRUE(three.supported) << three.reason;
  ASSERT_TRUE(both.supported) << both.reason;
  EXPECT_GT(lastWork(three, "RECURSIVE_EXTEND"),
            lastWork(one, "RECURSIVE_EXTEND"));
  EXPECT_GT(lastWork(both, "RECURSIVE_EXTEND"),
            lastWork(three, "RECURSIVE_EXTEND"));
}

TEST_F(ExecutionCostPhysicalColumns, RecursiveMissingStatisticsRemainUnknown) {
  const auto cost =
      preparedCost("MATCH (a:V)-[:E*1..3]->(b:V) RETURN count(*)", {}, false);
  EXPECT_FALSE(cost.supported);
  EXPECT_NE(cost.reason.find("source cardinality statistics"),
            std::string::npos);
}

TEST_F(ExecutionCostPhysicalColumns,
       ShortestPathWorkUsesSourceDomainAndHasHeapWork) {
  sourceStats();
  const auto cost =
      preparedCost("MATCH (a:V)-[p:E* SHORTEST 1..4]->(b:V) RETURN count(*)");
  ASSERT_TRUE(cost.supported) << cost.reason;
  EXPECT_GT(lastWork(cost, "RECURSIVE_EXTEND"), 0u);
  EXPECT_NE(executionCostJson(cost).find("whole typed source V/E"),
            std::string::npos);
}

TEST_F(ExecutionCostPhysicalColumns,
       RecursiveOutputSurvivesOptimizerAndCountsTheAcceptedHopRange) {
  sourceStats(100, 200);
  const auto rows = [&](const std::string& pattern) {
    auto prepared = context->prepare("MATCH (a:V) WHERE a.id=1 WITH a MATCH " + pattern +
        " WITH DISTINCT b RETURN b.id");
    EXPECT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
    uint64_t recursive = 0;
    walk(prepared->logicalPlan->getLastOperator(), [&](const Op& op) {
      if (op->getOperatorType() == LogicalOperatorType::RECURSIVE_EXTEND)
        recursive = op->getCardinality();
    });
    return recursive;
  };
  EXPECT_EQ(rows("(a)-[:E* SHORTEST 1..3]->(b:V)"), 14u);
  EXPECT_EQ(rows("(a)-[:E* SHORTEST 1..3]-(b:V)"), 84u);
  EXPECT_EQ(rows("(a)-[:E* SHORTEST 1..4]-(b:V)"), 100u);
  EXPECT_EQ(rows("(a)-[:E*2..3]->(b:V)"), 12u);
  sourceStats(100, 0);
  EXPECT_EQ(rows("(a)-[:E*0..3]->(b:V)"), 1u);
  EXPECT_EQ(rows("(a)-[:E*1..3]->(b:V)"), 0u);
}

TEST_F(ExecutionCostPhysicalColumns,
       UnoptimizedSourceGetVPreservesFiniteWalkAndFilteredPopulations) {
  const auto check = [&](const std::string& query, uint64_t expected) {
    SCOPED_TRACE(query);
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    Planner planner(context.get());
    auto plan = planner.getBestPlan(*statement);
    // Source-cardinality export consumes this pre-optimizer population.
    EXPECT_EQ(plan->getCardinality(), expected);
    walk(plan->getLastOperator(), [&](const Op& op) {
      if (op->getOperatorType() == LogicalOperatorType::GET_V) {
        EXPECT_EQ(op->getCardinality(), op->getChild(0)->getCardinality());
      }
    });
    optimizer::Optimizer::optimize(plan.get(), context.get(), planner.getCardinalityEstimator());
    EXPECT_EQ(plan->getCardinality(), expected);
    const auto cost = estimateExecutionCost(*plan, context.get());
    EXPECT_TRUE(cost.supported) << cost.reason;
  };
  sourceStats(100, 200);
  check("MATCH (a:V)-[:E*2..3]->(b:V) RETURN a,b", 1200);
  check("MATCH (a:V)-[:E*1..3]-(b:V) RETURN a,b", 8400);
  check("MATCH (a:V)-[:E]->(b:V) RETURN a,b", 200);
  check("MATCH (a:V)-[e:E]->(b:V) WHERE e.w > 0 RETURN a,b", 100);
  sourceStats(100, 0);
  check("MATCH (a:V)-[:E*0..3]->(b:V) RETURN a,b", 100);
  check("MATCH (a:V)-[:E*1..3]->(b:V) RETURN a,b", 0);
}

TEST_F(ExecutionCostPhysicalColumns,
       TypedTerminalSourceCardinalityIsStableBeforeOptimization) {
  main::MetadataManager source;
  source.updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: Root
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: Descendant
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: Owner
      type_id: 2
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: PARENT
      type_id: 0
      properties: []
      vertex_type_pair_relations:
        - {source_vertex: Descendant, destination_vertex: Descendant, relation: MANY_TO_MANY}
        - {source_vertex: Descendant, destination_vertex: Root, relation: MANY_TO_MANY}
    - type_name: OWNS
      type_id: 1
      properties: []
      vertex_type_pair_relations:
        - {source_vertex: Owner, destination_vertex: Root, relation: MANY_TO_MANY}
)yaml"));
  source.updateStats(std::string(R"({"vertex_type_statistics":[
    {"type_name":"Root","count":10},{"type_name":"Descendant","count":20},
    {"type_name":"Owner","count":2}],"edge_type_statistics":[
    {"type_name":"PARENT","vertex_type_pair_statistics":[
      {"source_vertex":"Descendant","destination_vertex":"Descendant","count":10},
      {"source_vertex":"Descendant","destination_vertex":"Root","count":10}]},
    {"type_name":"OWNS","vertex_type_pair_statistics":[
      {"source_vertex":"Owner","destination_vertex":"Root","count":10}]}]})"));
  main::ClientContext sourceContext(&source);
  // Reverse traversal has 10 seeds, 10 first descendants, and a 1/2
  // continuation mean: the finite typed transition sum rounds to 30 rows.
  // GET_V must not replace it with scalar_mean * INT32_MAX.
  for (const auto& projection : {"owner AS key_0, message AS key_1",
                                "message AS key_0, owner AS key_1"}) {
    SCOPED_TRACE(projection);
    auto parsed = parser::Parser::parseQuery(
        "MATCH (owner:Owner)-[:OWNS]->(root:Root), "
        "(message:Descendant:Root)-[:PARENT*0..]->(root) RETURN " + std::string(projection));
    binder::Binder binder(&sourceContext);
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    Planner planner(&sourceContext);
    auto plan = planner.getBestPlan(*statement);
    EXPECT_EQ(plan->getCardinality(), 30u);
    size_t recursiveCount = 0;
    walk(plan->getLastOperator(), [&](const Op& op) {
      if (op->getOperatorType() == LogicalOperatorType::RECURSIVE_EXTEND) {
        ++recursiveCount;
        EXPECT_EQ(op->getCardinality(), 30u);
      }
      if (op->getOperatorType() == LogicalOperatorType::GET_V) {
        EXPECT_EQ(op->getCardinality(), op->getChild(0)->getCardinality());
      }
    });
    EXPECT_EQ(recursiveCount, 1u);
    optimizer::Optimizer::optimize(plan.get(), &sourceContext, planner.getCardinalityEstimator());
    EXPECT_EQ(plan->getCardinality(), 30u);
    const auto cost = estimateExecutionCost(*plan, &sourceContext);
    EXPECT_TRUE(cost.supported) << cost.reason;
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       CompletePropertyHistogramPricesLiteralFiltersAndConditionalDegree) {
  const std::string stats = R"({"vertex_type_statistics":[{"type_name":"V","count":100}],
    "edge_type_statistics":[{"type_name":"E","vertex_type_pair_statistics":[
      {"source_vertex":"V","destination_vertex":"V","count":200}]}],
    "degree_statistics":{"version":1,"endpoints":[
      {"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"OUT",
       "vertex_count":100,"edge_count":200,"nonzero_vertex_count":27},
      {"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"IN",
       "vertex_count":100,"edge_count":200,"nonzero_vertex_count":82}]},
    "property_statistics":{"version":1,"scope":"visible_typed_vertex_properties","properties":[
      {"vertex_type":"V","property":"name","type":"STRING","vertex_count":100,
       "null_count":0,"complete":true,"values":[
         {"value":"hot","count":2,"endpoint_degrees":[{"relationship":"E","source_vertex":"V",
          "destination_vertex":"V","direction":"OUT","edge_count":150,"nonzero_vertex_count":2},
          {"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"IN",
           "edge_count":120,"nonzero_vertex_count":2}]},
         {"value":"cold","count":98,"endpoint_degrees":[{"relationship":"E","source_vertex":"V",
          "destination_vertex":"V","direction":"OUT","edge_count":50,"nonzero_vertex_count":25},
          {"relationship":"E","source_vertex":"V","destination_vertex":"V","direction":"IN",
           "edge_count":80,"nonzero_vertex_count":80}]}]}]}})";
  metadata->updateStats(stats);
  const auto scanRows = [&](const std::string& predicate) {
    auto prepared = context->prepare("MATCH (a:V) WHERE " + predicate + " RETURN a.id");
    EXPECT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
    return prepared->logicalPlan->getCardinality();
  };
  EXPECT_EQ(scanRows("a.name='hot'"), 2u);
  EXPECT_EQ(scanRows("a.name=CAST('hot','STRING')"), 2u);
  EXPECT_EQ(scanRows("a.name='absent'"), 0u);
  EXPECT_EQ(scanRows("a.name='hot' AND a.name='hot'"), 2u);
  EXPECT_EQ(scanRows("a.name='hot' AND CAST('hot','STRING')=a.name"), 2u);
  // Equal literal bytes cannot merge predicates on independent bindings.
  auto parsed = parser::Parser::parseQuery(
      "MATCH(a:V),(b:V) WHERE a.name='hot' AND b.name='hot' RETURN a,b");
  binder::Binder binder(context.get());
  binder.setAllowIndexRewrite(false);
  auto statement = binder.bind(*parsed.front());
  const auto& match = statement->constCast<binder::BoundRegularQuery>()
      .getSingleQuery(0)->getQueryPart(0)->getReadingClause(0)->constCast<binder::BoundMatchClause>();
  LogicalDummyScan crossInput;
  crossInput.setCardinality(10000);
  EXPECT_EQ(CardinalityEstimator(context.get()).estimateFilter(crossInput, *match.getPredicate()), 4u);
  auto prepared = context->prepare(
      "MATCH (a:V)-[:E]->(b:V) WHERE a.name='hot' RETURN b.id");
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  EXPECT_EQ(prepared->logicalPlan->getCardinality(), 150u)
      << prepared->logicalPlan->toString();
  auto filtered = context->prepare("MATCH (b:V) WHERE b.name='hot' RETURN b.id");
  ASSERT_TRUE(filtered->isSuccess()) << filtered->getErrorMessage();
  std::shared_ptr<Expression> predicate;
  walk(filtered->logicalPlan->getLastOperator(), [&](const Op& op) {
    if (op->getOperatorType() == LogicalOperatorType::SCAN_NODE_TABLE)
      predicate = op->constCast<LogicalScanNodeTable>().getPredicates();
  });
  ASSERT_TRUE(predicate);
  predicate = predicate->copy();
  for (const auto& child : predicate->getChildren())
    if (child->expressionType == common::ExpressionType::PROPERTY)
      child->cast<binder::PropertyExpression>().setUniqueVarName(gopt::DEFAULT_ALIAS_NAME);
  auto edge = extend(scan(), "a", "b", "e", ExtendOpt::EDGE);
  edge->setCardinality(200);
  auto getv = std::make_shared<LogicalGetV>(nodes.at("b")->getInternalID(),
      nodes.at("b")->getTableIDs(), expression_vector{}, GetVOpt::END, rels.at("e"),
      edge, std::make_unique<Schema>(), 200);
  getv->setPredicates(predicate);
  EXPECT_EQ(CardinalityEstimator(context.get()).estimateGetV(*getv), 120u);
  auto inconsistent = stats;
  inconsistent.replace(inconsistent.find("\"edge_count\":150"),
                       std::string("\"edge_count\":150").size(), "\"edge_count\":149");
  metadata->updateStats(inconsistent);
  const auto observation = context->getStatsManager()->getPropertyValueStatistics(
      nodes.at("a")->getTableIDs().front(), "name", std::string("hot"));
  ASSERT_TRUE(observation);
  EXPECT_EQ(observation->value_count, 2u);
  // The OUT buckets sum to 199 instead of 200. Retain valid IN evidence
  // and the independent property frequencies, discarding only the bad series.
  ASSERT_EQ(observation->endpoint_degrees.size(), 1u);
  EXPECT_EQ(observation->endpoint_degrees.begin()->first.direction,
            common::RelDataDirection::BWD);
  EXPECT_EQ(scanRows("a.name='hot'"), 2u);
  auto incomplete = stats;
  incomplete.replace(incomplete.find("\"complete\":true"), 15, "\"complete\":false");
  metadata->updateStats(incomplete);
  EXPECT_EQ(scanRows("a.name='hot'"), 15u);
  sourceStats(100, 200);
  EXPECT_EQ(scanRows("a.name='hot'"), 15u);  // Old histograms cannot survive a refresh.
}

TEST_F(ExecutionCostPhysicalColumns,
       SparseIntersectionDoesNotTurnPositiveEstimatesIntoObservedEmpty) {
  const std::string query = "MATCH(a:V)-[:E]->(b:V)-[:E]->(c:V),"
      "(a)-[:E]->(c) WHERE a.id=1 RETURN c.id";
  sourceStats(100, 200);
  auto prepared = context->prepare(query);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  bool intersection = false;
  walk(prepared->logicalPlan->getLastOperator(), [&](const Op& op) {
    if (op->getOperatorType() != LogicalOperatorType::INTERSECT) return;
    intersection = true;
    EXPECT_GT(op->getCardinality(), 0u);
    for (const auto& child : op->getChildren()) EXPECT_GT(child->getCardinality(), 0u);
  });
  EXPECT_TRUE(intersection) << prepared->logicalPlan->toString();
  EXPECT_GT(prepared->logicalPlan->getCardinality(), 0u);
  sourceStats(100, 0);
  prepared = context->prepare(query);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  EXPECT_EQ(prepared->logicalPlan->getCardinality(), 0u)
      << prepared->logicalPlan->toString();
}

TEST_F(ExecutionCostPhysicalColumns,
       MandatoryOuterPropertyFilterPrecedesTheNextMatch) {
  sourceStats(100, 200);
  auto prepared = context->prepare("MATCH (a:V) WITH DISTINCT a "
      "MATCH (a)-[:E]->(b:V) WHERE a.x>0 AND b.x=2 RETURN a.id,b.id");
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage();
  // The a.x filter is applied before the next MATCH expands: either as a
  // FILTER over the DISTINCT prefix or pushed into the prefix's node scan.
  const auto filtersAx = [](const Op& op) {
    if (op->getOperatorType() == LogicalOperatorType::FILTER)
      return op->constCast<LogicalFilter>().getPredicate()->toString().find("a.x") != std::string::npos;
    if (op->getOperatorType() != LogicalOperatorType::SCAN_NODE_TABLE) return false;
    const auto predicates = op->constCast<LogicalScanNodeTable>().getPredicates();
    return predicates != nullptr && predicates->toString().find("a.x") != std::string::npos;
  };
  bool filteredAnchor = false;
  walk(prepared->logicalPlan->getLastOperator(), [&](const Op& op) {
    if (op->getOperatorType() == LogicalOperatorType::FILTER && filtersAx(op)) {
      bool hasPrefix = false, hasExpansion = false;
      walk(op->getChild(0), [&](const Op& input) {
        hasPrefix |= input->getOperatorType() == LogicalOperatorType::DISTINCT;
        hasExpansion |= input->getOperatorType() == LogicalOperatorType::EXTEND;
      });
      filteredAnchor |= hasPrefix && !hasExpansion;
    }
    if (op->getOperatorType() == LogicalOperatorType::DISTINCT) {
      bool filtered = false, hasExpansion = false;
      walk(op->getChild(0), [&](const Op& input) {
        filtered |= filtersAx(input);
        hasExpansion |= input->getOperatorType() == LogicalOperatorType::EXTEND;
      });
      filteredAnchor |= filtered && !hasExpansion;
    }
  });
  EXPECT_TRUE(filteredAnchor) << prepared->logicalPlan->toString();
}

TEST_F(ExecutionCostPhysicalColumns,
       ScalarSetRequiresOptInAndExplicitMaintenanceContract) {
  sourceStats();
  const std::string query = "MATCH (a:V) SET a.x=7";
  EXPECT_FALSE(preparedCost(query).supported);
  const auto unknown = preparedCost(query, {true, false});
  EXPECT_FALSE(unknown.supported);
  EXPECT_NE(unknown.reason.find("maintenance"), std::string::npos);
  const auto known = preparedCost(query, {true, true});
  ASSERT_TRUE(known.supported) << known.reason;
  EXPECT_GT(lastWork(known, "SET_PROPERTY"), 100u);
  sourceStats(0, 0);
  const auto empty = preparedCost(query, {true, true});
  ASSERT_TRUE(empty.supported) << empty.reason;
  EXPECT_GT(lastWork(empty, "SET_PROPERTY"),
            0u);  // Statement dispatch/commit still exists.
}

TEST_F(ExecutionCostPhysicalColumns,
       EdgeSetUsesDegreeSquareMomentsWhenAvailable) {
  sourceStats(100, 200, false);
  const std::string query = "MATCH (a:V)-[e:E]->(b:V) SET e.w=3";
  const auto fallback = preparedCost(query, {true, true});
  ASSERT_TRUE(fallback.supported) << fallback.reason;
  sourceStats(100, 200, true);
  const auto moments = preparedCost(query, {true, true});
  ASSERT_TRUE(moments.supported) << moments.reason;
  EXPECT_GT(lastWork(fallback, "SET_PROPERTY"),
            lastWork(moments, "SET_PROPERTY"));
  EXPECT_NE(executionCostJson(moments).find("degree-square"),
            std::string::npos);
}

TEST_F(ExecutionCostPhysicalColumns, PropertyOptInDoesNotEnableOtherMutations) {
  sourceStats();
  const auto cost = preparedCost("MATCH (a:V) DELETE a", {true, true});
  EXPECT_FALSE(cost.supported);
  EXPECT_NE(cost.reason.find("unsupported execution-cost operator"),
            std::string::npos);
}

TEST_F(ExecutionCostPhysicalColumns,
       CorrelatedOptionalSetRetainsEveryEdgeGroup) {
  sourceStats(100, 200, true);
  const auto cost = preparedCost(
      "MATCH (a:V)-[e:E]->(b:V) OPTIONAL MATCH (a)-[:E]->(m:V)-[:E]->(b) "
      "WITH e, count(m) AS n SET e.w = n",
      {true, true});
  ASSERT_TRUE(cost.supported) << cost.reason;
  bool sawSet = false;
  for (const auto& op : cost.operators) {
    if (op.type == "SET_PROPERTY") {
      sawSet = true;
      EXPECT_EQ(op.inputRows, 200u);
      EXPECT_EQ(op.outputRows, 200u);
      EXPECT_GT(op.localWork, 200u);
    }
    if (op.type == "EXPRESSIONS_SCAN") {
      EXPECT_GE(op.outputRows, 100u);
    }
  }
  EXPECT_TRUE(sawSet);
}

TEST_F(ExecutionCostPhysicalColumns,
       PriorAggregateValueDoesNotInventNewGroupDimension) {
  sourceStats();
  const auto cost = preparedCost(
      "MATCH (a:V)-[:E]->(b:V) WITH a, count(b) AS n "
      "MATCH (a)-[:E]->(c:V) RETURN a, n, count(c)");
  ASSERT_TRUE(cost.supported) << cost.reason;
  size_t aggregates = 0;
  for (const auto& op : cost.operators) {
    if (op.type == "AGGREGATE") {
      ++aggregates;
      EXPECT_LE(op.outputRows, 100u);
      EXPECT_GT(op.outputRows, 0u);
    }
  }
  EXPECT_EQ(aggregates, 2u);
}

TEST_F(ExecutionCostPhysicalColumns,
       IndependentBindingsRemainSeparateGroupDimensions) {
  sourceStats();
  const auto cost = preparedCost("MATCH (a:V), (b:V) RETURN a,b,count(*)");
  ASSERT_TRUE(cost.supported) << cost.reason;
  for (const auto& op : cost.operators) {
    if (op.type == "AGGREGATE") {
      EXPECT_EQ(op.outputRows, 10000u);
    }
  }
}

TEST_F(ExecutionCostPhysicalColumns,
       EngineMaximumWalkBoundUsesFiniteMeanSeries) {
  sourceStats(100, 50);
  const auto finite =
      preparedCost("MATCH (a:V)-[:E*0..]->(b:V) RETURN count(*)");
  ASSERT_TRUE(finite.supported) << finite.reason;
  EXPECT_GT(lastWork(finite, "RECURSIVE_EXTEND"), 0u);
  sourceStats(100, 200);
  const auto divergent =
      preparedCost("MATCH (a:V)-[:E*0..]->(b:V) RETURN count(*)");
  EXPECT_FALSE(divergent.supported);
  EXPECT_EQ(divergent.work, std::numeric_limits<uint64_t>::max());
  EXPECT_NE(divergent.reason.find("overflow"), std::string::npos);
}

// These tests register real FILL metadata, but never execute a FILL or open a
// graph. Source degree vectors are computed from the tiny edge lists below;
// no measured candidate cardinality or query time enters the estimates.
class EndpointSetCardinality : public ::testing::Test {
 protected:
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
    - type_name: B
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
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
    - type_name: Pair
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: A, destination_vertex: B, relation: MANY_TO_MANY}
      properties: []
    - type_name: ReversePair
      type_id: 3
      vertex_type_pair_relations:
        - {source_vertex: B, destination_vertex: A, relation: MANY_TO_MANY}
      properties: []
    - type_name: SamePair
      type_id: 4
      vertex_type_pair_relations:
        - {source_vertex: A, destination_vertex: A, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
    auto parsed = parser::Parser::parseQuery(
        "MATCH (a:A)-[p:Pair]->(b:B), (b)-[v:ReversePair]->(a), "
        "(a)-[r:R]->(c:B), (d:A)-[t:R]->(b), "
        "(a)-[s:S]->(x:A), (a)-[ss:SamePair]->(y:A), (y)-[s2:S]->(z:A) "
        "RETURN a,b,c,d,x,y,z,p,v,r,t,s,ss,s2");
    binder::Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    const auto& regular = statement->constCast<binder::BoundRegularQuery>();
    const auto& match = regular.getSingleQuery(0)->getQueryPart(0)
        ->getReadingClause(0)->cast<binder::BoundMatchClause>();
    for (const auto& node : match.getQueryGraphCollection()->getQueryNodes())
      nodes.emplace(node->getVariableName(), node);
    for (const auto& rel : match.getQueryGraphCollection()->getQueryRels())
      rels.emplace(rel->getVariableName(), rel);
  }

  void fill(const std::string& source, const std::string& target = "Pair") {
    auto parsed = parser::Parser::parseQuery("FILL " + target + "() FROM (" + source + ")");
    binder::Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    ASSERT_NO_THROW(binder.bind(*parsed.front()));
    for (const auto* entry : context->getCatalog()->getExtendedIndexEntries(context->getTransaction()))
      context->getCatalog()->markExtendedIndexReady(entry->getName());
  }

  static std::string array(const std::vector<std::string>& values) {
    std::string result = "[";
    for (size_t i = 0; i < values.size(); ++i) result += (i ? "," : "") + values[i];
    return result + "]";
  }
  struct Degree {
    std::string relation, from, to, direction;
    std::vector<uint64_t> values;
    bool unique;
    std::string key() const {
      return "{\"relationship\":\"" + relation + "\",\"source_vertex\":\"" + from +
          "\",\"destination_vertex\":\"" + to + "\",\"direction\":\"" + direction + "\"}";
    }
    std::string owner() const { return direction == "OUT" ? from : to; }
  };
  void observations(bool uniqueness = true, bool parallel = false,
                    bool moments = true, bool actualDerived = false, bool empty = false,
                    const std::string& propertyStatistics = "") {
    // R={(A0,B0),(A0,B1),(A0,B2),(A1,B0)}. S includes the self-loop (A0,A0).
    // Extra parallel copies of (A0,B0) do not change the endpoint set.
    const std::vector<uint64_t> out = empty ? std::vector<uint64_t>(4) :
        std::vector<uint64_t>{parallel ? 5u : 3u, 1, 0, 0};
    const std::vector<uint64_t> in = empty ? std::vector<uint64_t>(4) :
        std::vector<uint64_t>{parallel ? 4u : 2u, 1, 1, 0};
    const std::vector<uint64_t> distinctOut = empty ? std::vector<uint64_t>(4) :
        std::vector<uint64_t>{3, 1, 0, 0};
    const std::vector<uint64_t> distinctIn = empty ? std::vector<uint64_t>(4) :
        std::vector<uint64_t>{2, 1, 1, 0};
    const std::vector<uint64_t> sameIn = empty ? std::vector<uint64_t>(4) :
        std::vector<uint64_t>{1, 1, 2, 0};
    std::vector<Degree> degrees{{"R","A","B","OUT",out,uniqueness},
        {"R","A","B","IN",in,uniqueness},
        {"S","A","A","OUT",distinctOut,uniqueness},
        {"S","A","A","IN",sameIn,uniqueness}};
    if (actualDerived) {
      degrees.push_back({"Pair","A","B","OUT",distinctOut,true});
      degrees.push_back({"Pair","A","B","IN",distinctIn,true});
    }
    std::vector<std::string> endpoints, pairs;
    const uint64_t distinct = empty ? 0 : 4;
    for (const auto& first : degrees) {
      uint64_t total = 0, positive = 0;
      for (const auto value : first.values) { total += value; positive += value != 0; }
      auto record = first.key();
      record.pop_back();
      record += ",\"vertex_count\":4,\"edge_count\":" + std::to_string(total) +
          ",\"nonzero_vertex_count\":" + std::to_string(positive);
      if (first.unique) record += ",\"distinct_endpoint_pair_count\":" + std::to_string(distinct);
      endpoints.push_back(record + "}");
      if (!moments) continue;
      for (const auto& second : degrees) {
        if (first.owner() != second.owner()) continue;
        uint64_t product = 0, present = 0, both = 0;
        for (size_t i = 0; i < first.values.size(); ++i) {
          product += first.values[i] * second.values[i];
          present += first.values[i] ? second.values[i] : 0;
          both += first.values[i] && second.values[i];
        }
        pairs.push_back("{\"first\":" + first.key() + ",\"second\":" + second.key() +
            ",\"degree_product_sum\":" + std::to_string(product) +
            ",\"present_first_degree_second_sum\":" + std::to_string(present) +
            ",\"positive_both_count\":" + std::to_string(both) + "}");
      }
    }
    const auto edge = [](const char* name, const char* from, const char* to, uint64_t rows) {
      return std::string("{\"type_name\":\"") + name + "\",\"vertex_type_pair_statistics\":[{" +
          "\"source_vertex\":\"" + from + "\",\"destination_vertex\":\"" + to +
          "\",\"count\":" + std::to_string(rows) + "}]}";
    };
    const auto base = empty ? 0 : (parallel ? 6 : 4);
    // A global incomplete collection is not evidence that these individually
    // present, exact endpoint observations were sampled or truncated.
    metadata->updateStats(std::string(R"({"vertex_type_statistics":[{"type_name":"A","count":4},
      {"type_name":"B","count":4}],"edge_type_statistics":)") +
        array({edge("R","A","B",base), edge("S","A","A",distinct),
            edge("Pair","A","B",distinct), edge("ReversePair","B","A",distinct),
            edge("SamePair","A","A",distinct)}) +
        ",\"degree_statistics\":{\"version\":1,\"complete\":false,\"distinct_pair_count_complete\":false," +
        "\"endpoints\":" + array(endpoints) + ",\"pairs\":" + array(pairs) + "}" + propertyStatistics + "}");
  }

  Op scan(const char* variable, uint64_t rows = 4) {
    const auto node = nodes.at(variable);
    return std::make_shared<LogicalScanNodeTable>(node->getInternalID(), node->getTableIDs(),
        expression_vector{}, rows);
  }
  std::shared_ptr<LogicalExtend> extend(Op input, const char* from, const char* to,
      const char* relationship, Direction direction, uint64_t rows = 0) {
    return std::make_shared<LogicalExtend>(nodes.at(from), nodes.at(to), rels.at(relationship),
        direction, true, expression_vector{}, std::move(input), rows);
  }
  Op arrival(const char* relationship = "p", Direction direction = Direction::FWD,
             uint64_t rows = 4) {
    return extend(scan("a"), "a", "b", relationship, direction, rows);
  }
  CardinalityEstimator estimator(bool planning = false) {
    CardinalityEstimator result(context.get());
    if (planning) result.beginPlanning();
    for (const auto& [_, node] : nodes)
      result.addNodeIDDomAndStats(context->getTransaction(), *node->getInternalID(), node->getTableIDs());
    return result;
  }
  ExecutionCostEstimate queryCost(const std::string& query) {
    auto parsed = parser::Parser::parseQuery(query);
    binder::Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    Planner planner(context.get());
    auto plan = planner.getBestPlan(*statement);
    optimizer::Optimizer::optimize(plan.get(), context.get(), planner.getCardinalityEstimator());
    return estimateExecutionCost(*plan, context.get());
  }
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
  std::map<std::string, std::shared_ptr<NodeExpression>> nodes;
  std::map<std::string, std::shared_ptr<RelExpression>> rels;
};

TEST_F(EndpointSetCardinality, UniquePairsInheritSourceArrivalAndExtensionMoments) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations();
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(arrival(), "a","c","r",Direction::FWD)), 10u);
  EXPECT_EQ(cost.estimateExtend(*extend(arrival(), "b","d","t",Direction::BWD)), 6u);
  auto source = extend(scan("a"), "a","c","r",Direction::FWD,4);
  EXPECT_EQ(cost.estimateExtend(*extend(source, "a","b","p",Direction::FWD)), 10u);
}

TEST_F(EndpointSetCardinality, PlanningLookupResetsNegativeFillAndDroppedDefinitions) {
  const auto table = rels.at("p")->getTableIDs().front();
  auto* catalog = context->getCatalog();
  PlanningCatalogLookup lookup(context.get());
  lookup.beginPlanning();
  EXPECT_TRUE(lookup.getExtendedIndexEntriesForTable(table).empty());
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  lookup.beginPlanning();
  const auto entries = lookup.getExtendedIndexEntriesForTable(table);
  ASSERT_EQ(entries.size(), 1u);
  const auto originalOID = entries.front()->getOID();
  catalog->dropExtendedIndex(context->getTransaction(), table,
                            entries.front()->getIndexName());
  lookup.beginPlanning();
  EXPECT_TRUE(lookup.getExtendedIndexEntriesForTable(table).empty());
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  lookup.beginPlanning();
  const auto recreated = lookup.getExtendedIndexEntriesForTable(table);
  ASSERT_EQ(recreated.size(), 1u);
  EXPECT_NE(recreated.front()->getOID(), originalOID);
  EXPECT_EQ(recreated.front()->getTableID(), table);
}

TEST_F(EndpointSetCardinality, StandaloneLookupDoesNotCacheCatalogMutations) {
  const auto table = rels.at("p")->getTableIDs().front();
  PlanningCatalogLookup lookup(context.get());
  EXPECT_TRUE(lookup.getExtendedIndexEntriesForTable(table).empty());
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  auto entries = lookup.getExtendedIndexEntriesForTable(table);
  ASSERT_EQ(entries.size(), 1u);
  context->getCatalog()->dropExtendedIndex(context->getTransaction(), table,
                                          entries.front()->getIndexName());
  EXPECT_TRUE(lookup.getExtendedIndexEntriesForTable(table).empty());
}

TEST_F(EndpointSetCardinality, PlanningLookupDoesNotMemoizeReadyStateOrSourceStatistics) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations();
  auto cost = estimator(true);
  const auto op = extend(arrival(), "a", "c", "r", Direction::FWD);
  EXPECT_EQ(cost.estimateExtend(*op), 10u);
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto name = entries.front()->getName();
  context->getCatalog()->markExtendedIndexBuilding(name);
  EXPECT_EQ(cost.estimateExtend(*op), 4u);
  context->getCatalog()->markExtendedIndexReady(name);
  EXPECT_EQ(cost.estimateExtend(*op), 10u);
  observations(false);
  EXPECT_EQ(cost.estimateExtend(*op), 4u);
}

TEST_F(EndpointSetCardinality, StandaloneObservedRowsRemainDynamic) {
  const auto table = rels.at("r")->getTableIDs().front();
  const auto* transaction = context->getTransaction();
  PlanningCatalogLookup lookup(context.get());
  const auto checkOriginal = [&] {
    auto stats = context->getStatsManager();
    const auto expected = stats->hasTableCardinality(table)
        ? std::optional<uint64_t>{stats->getTable(table)->getNumTotalRows(transaction)}
        : std::nullopt;
    EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), expected);
  };
  checkOriginal();
  observations();
  checkOriginal();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 4u);
  observations(true, true);
  checkOriginal();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 6u);
  observations(true, false, true, false, true);
  checkOriginal();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 0u);
  metadata->updateStats(std::string(R"({"vertex_type_statistics":[],"edge_type_statistics":[]})"));
  checkOriginal();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), std::nullopt);
}

TEST_F(EndpointSetCardinality, PlanningObservedRowsSnapshotUnknownZeroAndPositive) {
  const auto table = rels.at("r")->getTableIDs().front();
  const auto node = nodes.at("a")->getTableIDs().front();
  const auto* transaction = context->getTransaction();
  PlanningCatalogLookup lookup(context.get());
  lookup.beginPlanning();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), std::nullopt);
  observations(true, false, true, false, true);
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), std::nullopt);
  lookup.beginPlanning();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 0u);
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, node), 4u);
  observations(true, true);
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 0u);
  lookup.beginPlanning();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 6u);
  metadata->updateStats(std::string(R"({"vertex_type_statistics":[],"edge_type_statistics":[]})"));
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), 6u);
  lookup.beginPlanning();
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, table), std::nullopt);
  EXPECT_EQ(lookup.getObservedTableCardinality(transaction, node), std::nullopt);
}

TEST_F(EndpointSetCardinality, PlanningObservedRowsResetOnEveryTransactionIdentityBoundary) {
  const auto table = rels.at("r")->getTableIDs().front();
  const auto id = transaction::Transaction::START_TRANSACTION_ID + 1;
  const auto type = transaction::TransactionType::READ_ONLY;
  transaction::Transaction first(type, id, 10);
  std::optional<transaction::Transaction> second;
  second.emplace(type, id, 10);
  PlanningCatalogLookup lookup(context.get());
  lookup.beginPlanning();
  observations();
  EXPECT_EQ(lookup.getObservedTableCardinality(&first, table), 4u);
  observations(true, true);
  // Same ID and timestamp, but a different transaction object.
  EXPECT_EQ(lookup.getObservedTableCardinality(&*second, table), 6u);
  const auto address = &*second;
  observations(true, false, true, false, true);
  second.emplace(type, id + 1, 10);
  ASSERT_EQ(&*second, address);
  EXPECT_EQ(lookup.getObservedTableCardinality(&*second, table), 0u);
  metadata->updateStats(std::string(R"({"vertex_type_statistics":[],"edge_type_statistics":[]})"));
  second.emplace(type, id + 1, 11);
  ASSERT_EQ(&*second, address);
  EXPECT_EQ(lookup.getObservedTableCardinality(&*second, table), std::nullopt);
}

TEST_F(EndpointSetCardinality, ReusedRecursivePlannerRefreshesScalarObservations) {
  const std::string query = "MATCH (a:A)-[:S*1..3]->(b:A) RETURN count(*)";
  observations();
  auto parsed = parser::Parser::parseQuery(query);
  binder::Binder binder(context.get());
  binder.setAllowIndexRewrite(false);
  auto statement = binder.bind(*parsed.front());
  Planner planner(context.get());
  const auto estimate = [&] {
    auto plan = planner.getBestPlan(*statement);
    optimizer::Optimizer::optimize(plan.get(), context.get(), planner.getCardinalityEstimator());
    return estimateExecutionCost(*plan, context.get());
  };
  const auto original = estimate();
  ASSERT_TRUE(original.supported) << original.reason;
  EXPECT_EQ(executionCostJson(original), executionCostJson(queryCost(query)));
  observations(true, false, true, false, true);
  const auto empty = estimate();
  ASSERT_TRUE(empty.supported) << empty.reason;
  EXPECT_EQ(executionCostJson(empty), executionCostJson(queryCost(query)));
  EXPECT_LT(empty.work, original.work);
  observations();
  EXPECT_EQ(executionCostJson(estimate()), executionCostJson(original));
}

TEST_F(EndpointSetCardinality, ReusedPlannerRefreshesCatalogAfterBinding) {
  observations();
  auto parsed = parser::Parser::parseQuery(
      "MATCH (a:A)-[:Pair]->(b:B)<-[:Pair]-(c:A) RETURN a,b,c");
  binder::Binder binder(context.get());
  binder.setAllowIndexRewrite(false);
  auto statement = binder.bind(*parsed.front());
  Planner planner(context.get());
  const auto estimate = [&] {
    auto plan = planner.getBestPlan(*statement);
    optimizer::Optimizer::optimize(plan.get(), context.get(), planner.getCardinalityEstimator());
    return estimateExecutionCost(*plan, context.get());
  };
  const auto original = estimate();
  ASSERT_TRUE(original.supported) << original.reason;
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  const auto ready = estimate();
  const auto fresh = queryCost("MATCH (a:A)-[:Pair]->(b:B)<-[:Pair]-(c:A) RETURN a,b,c");
  ASSERT_TRUE(ready.supported) << ready.reason;
  EXPECT_EQ(executionCostJson(ready), executionCostJson(fresh));
  EXPECT_NE(ready.work, original.work);
  const auto entries = context->getCatalog()->getExtendedIndexEntries(context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  context->getCatalog()->dropExtendedIndex(context->getTransaction(), entries.front()->getTableID(),
                                          entries.front()->getIndexName());
  const auto dropped = estimate();
  EXPECT_EQ(executionCostJson(dropped), executionCostJson(original));
  observations(true, false, true, false, true);
  const auto empty = estimate();
  const auto freshEmpty = queryCost("MATCH (a:A)-[:Pair]->(b:B)<-[:Pair]-(c:A) RETURN a,b,c");
  EXPECT_EQ(executionCostJson(empty), executionCostJson(freshEmpty));
  EXPECT_NE(empty.work, dropped.work);
}

TEST_F(EndpointSetCardinality, PlanningTableLookupRespectsTransactionVisibility) {
  // Keep this version-chain test separate from the imported graph snapshot.
  // Every table in this catalog is created through the transaction API.
  main::MetadataManager transactionMetadata;
  main::ClientContext transactionContext(&transactionMetadata);
  auto* catalog = transactionContext.getCatalog();
  const auto writerID = transaction::Transaction::START_TRANSACTION_ID + 1;
  transaction::Transaction writer(transaction::TransactionType::WRITE, writerID, 0);
  transaction::Transaction reader(transaction::TransactionType::READ_ONLY, writerID + 1, 0);
  auto parsed = parser::Parser::parseQuery(
      "CREATE NODE TABLE UncommittedNode(id INT64, PRIMARY KEY(id))");
  binder::Binder binder(&transactionContext);
  auto statement = binder.bind(*parsed.front());
  const auto* info = statement->constCast<binder::BoundCreateTable>().getInfo();
  // Actual creation installs the deleted predecessor needed for transaction
  // visibility. Loaded snapshot entries need not have such a version chain.
  auto* entry = catalog->createTableEntry(&writer, *info);
  const auto table = entry->getOID();
  ASSERT_TRUE(entry->getPrev()->isDeleted());
  ASSERT_EQ(entry->getTimestamp(), writerID);
  PlanningCatalogLookup lookup(&transactionContext);
  lookup.beginPlanning();
  EXPECT_EQ(lookup.getTableCatalogEntry(&writer, table),
            catalog->getTableCatalogEntry(&writer, table));
  EXPECT_ANY_THROW(catalog->getTableCatalogEntry(&reader, table));
  EXPECT_ANY_THROW(lookup.getTableCatalogEntry(&reader, table));
  EXPECT_EQ(lookup.getTableCatalogEntry(&writer, table), entry);
  lookup.beginPlanning();
  EXPECT_ANY_THROW(lookup.getTableCatalogEntry(&reader, table));
  EXPECT_EQ(lookup.getTableCatalogEntry(&writer, table), entry);
  catalog->dropTableEntry(&writer, table);
  lookup.beginPlanning();
  EXPECT_ANY_THROW(catalog->getTableCatalogEntry(&writer, table));
  EXPECT_ANY_THROW(lookup.getTableCatalogEntry(&writer, table));
  EXPECT_ANY_THROW(catalog->getTableCatalogEntry(&reader, table));
  EXPECT_ANY_THROW(lookup.getTableCatalogEntry(&reader, table));
}

TEST_F(EndpointSetCardinality, RealBindingAndPlanningMatchBaseRelationshipCost) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations();
  const auto base = queryCost("MATCH (a:A)-[:R]->(b:B)<-[:R]-(c:A) RETURN a,b,c");
  const auto derived = queryCost("MATCH (a:A)-[:Pair]->(b:B)<-[:Pair]-(c:A) RETURN a,b,c");
  ASSERT_TRUE(base.supported) << base.reason;
  ASSERT_TRUE(derived.supported) << derived.reason;
  EXPECT_EQ(derived.work, base.work);
  const auto maximumExtend = [](const ExecutionCostEstimate& estimate) {
    uint64_t result = 0;
    for (const auto& op : estimate.operators)
      if (op.type == "EXTEND") result = std::max(result, op.outputRows);
    return result;
  };
  EXPECT_EQ(maximumExtend(base), 6u);
  EXPECT_EQ(maximumExtend(derived), 6u);
}

TEST_F(EndpointSetCardinality, ReversePrimaryKeysPreserveTypedEndpointOrder) {
  fill("MATCH (b:B)<-[:R]-(a:A) RETURN DISTINCT b.id,a.id", "ReversePair");
  observations();
  auto cost = estimator();
  EXPECT_EQ(cost.estimateExtend(*extend(arrival("v",Direction::BWD),
      "a","c","r",Direction::FWD)), 10u);
  EXPECT_EQ(cost.estimateExtend(*extend(arrival("v",Direction::BWD),
      "b","d","t",Direction::BWD)), 6u);
}

TEST_F(EndpointSetCardinality, DirectedSameLabelSetIncludesSelfLoopsWithoutSwappingDirections) {
  fill("MATCH (a:A)-[:S]->(b:A) RETURN DISTINCT a,b", "SamePair");
  observations();
  auto cost = estimator();
  auto same = extend(scan("a"), "a","y","ss",Direction::FWD,4);
  EXPECT_EQ(cost.estimateExtend(*extend(same,"a","x","s",Direction::FWD)), 10u);
  EXPECT_EQ(cost.estimateExtend(*extend(same,"y","z","s2",Direction::FWD)), 4u);
  EXPECT_EQ(cost.estimateExtend(*extend(same,"y","z","s2",Direction::BWD)), 6u);
  // A scalar alias must not inherit only half of a same-label BOTH read.
  auto source = extend(scan("a"), "a","x","s",Direction::FWD,4);
  EXPECT_EQ(cost.estimateExtend(*extend(source,"a","y","ss",Direction::BOTH)), 8u);
}

TEST_F(EndpointSetCardinality, ReversedSameLabelKeysSwapSourceIncidencesNotNodeDomains) {
  fill("MATCH (a:A)-[:S]->(b:A) RETURN DISTINCT b,a", "SamePair");
  observations();
  auto cost = estimator();
  auto reversed = extend(scan("a"), "a","y","ss",Direction::FWD,4);
  EXPECT_EQ(cost.estimateExtend(*extend(reversed,"a","x","s",Direction::FWD)), 4u);
  EXPECT_EQ(cost.estimateExtend(*extend(reversed,"y","z","s2",Direction::FWD)), 10u);
  EXPECT_EQ(cost.estimateExtend(*extend(reversed,"y","z","s2",Direction::BWD)), 4u);
}

TEST_F(EndpointSetCardinality, IdentityCarryKeepsTheRegisteredEndpointSetContract) {
  fill("MATCH (a:A)-[:R]->(b:B) WITH a AS x,b AS y RETURN DISTINCT x,y");
  observations();
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),10u);
}

TEST_F(EndpointSetCardinality, AggregateScopeDoesNotAcquireAnEndpointDistribution) {
  fill("MATCH (a:A)-[:R]->(b:B) WITH a,b,count(*) AS n RETURN DISTINCT a,b");
  observations();
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
}

TEST_F(EndpointSetCardinality, InlineFilterDoesNotInheritUnfilteredSourceMoments) {
  fill("MATCH (a:A {id:0})-[:R]->(b:B) RETURN DISTINCT a,b");
  observations();
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
}

TEST_F(EndpointSetCardinality,
       FilteredEndpointSetDoesNotApplyItsOwnerEqualityTwice) {
  fill("MATCH (a:A)-[:R]->(b:B) WHERE a.id=0 RETURN DISTINCT a,b");
  const std::string properties = R"(,"property_statistics":{"version":1,
    "scope":"visible_typed_vertex_properties","properties":[{
    "vertex_type":"A","property":"id","type":"INT64","vertex_count":4,
    "null_count":0,"complete":true,"values":[
      {"value":0,"count":1,"endpoint_degrees":[{"relationship":"R","source_vertex":"A",
       "destination_vertex":"B","direction":"OUT","edge_count":3,"nonzero_vertex_count":1}]},
      {"value":1,"count":1},{"value":2,"count":1},{"value":3,"count":1}]}]})";
  const auto rows = [&](const std::string& predicate = "a.id=0") {
    const auto cost = queryCost("MATCH(a:A)-[:Pair]->(b:B) WHERE " + predicate + " RETURN b.id");
    EXPECT_TRUE(cost.supported) << cost.reason;
    uint64_t output = 0;
    for (const auto& op : cost.operators) if (op.type == "EXTEND") output = op.outputRows;
    return output;
  };
  observations(true, false, true, false, false, properties);
  EXPECT_EQ(rows(), 3u);
  EXPECT_EQ(rows("CAST('0','INT64')=a.id"), 3u);
  EXPECT_EQ(rows("a.id IN [0]"), 1u);  // List lookups do not prove scalar equality.
  const auto arrivalRows = [&](int64_t value) {
    auto parsed = parser::Parser::parseQuery(
        "MATCH(a:A) WHERE a.id=" + std::to_string(value) + " RETURN a.id");
    binder::Binder binder(context.get());
    binder.setAllowIndexRewrite(false);
    auto statement = binder.bind(*parsed.front());
    const auto& match = statement->constCast<binder::BoundRegularQuery>()
        .getSingleQuery(0)->getQueryPart(0)->getReadingClause(0)->constCast<binder::BoundMatchClause>();
    std::shared_ptr<Expression> predicate(match.getPredicate()->copy());
    for (const auto& child : predicate->getChildren())
      if (child->expressionType == common::ExpressionType::PROPERTY)
        child->cast<binder::PropertyExpression>().setUniqueVarName(gopt::DEFAULT_ALIAS_NAME);
    auto reverse = extend(scan("b"), "b", "a", "p", Direction::BWD, 4);
    reverse->setExtendOpt(ExtendOpt::EDGE);
    auto getv = std::make_shared<LogicalGetV>(nodes.at("a")->getInternalID(),
        nodes.at("a")->getTableIDs(), expression_vector{}, GetVOpt::START, rels.at("p"),
        reverse, std::make_unique<Schema>(), 4);
    getv->setPredicates(predicate);
    return estimator().estimateGetV(*getv);
  };
  // An arrival from the other endpoint already satisfies the registered
  // equality. Preserve its supplied row count instead of discounting it again.
  EXPECT_EQ(arrivalRows(0), 4u);
  EXPECT_EQ(arrivalRows(1), 1u);  // A different equality is not implied.
  // Missing proof that DISTINCT preserves source edge multiplicity must keep
  // the ordinary derived-table estimate, even with a complete value histogram.
  observations(false, false, true, false, false, properties);
  EXPECT_EQ(rows(), 1u);
}

TEST_F(EndpointSetCardinality, FilteringWithDoesNotInheritTheWholeSourceDistribution) {
  // Incremental FILL keeps tuple predicates on MATCH (not after WITH).
  fill("MATCH (a:A)-[:R]->(b:B) WHERE a.id > 0 RETURN DISTINCT a,b");
  observations();
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
}

TEST_F(EndpointSetCardinality, MultipleSourceEdgesDoNotInheritOneEdgeDistribution) {
  fill("MATCH (a:A)-[:S]->(m:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations();
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
}

TEST_F(EndpointSetCardinality, UndirectedSourceDoesNotAcquireOneDirectedDistribution) {
  fill("MATCH (a:A)-[:S]-(b:A) RETURN DISTINCT a,b", "SamePair");
  observations();
  auto same = extend(scan("a"),"a","y","ss",Direction::FWD,4);
  EXPECT_EQ(estimator().estimateExtend(*extend(same,"a","x","s",Direction::FWD)),4u);
}

TEST_F(EndpointSetCardinality, UniquenessIsRequiredAndRecheckedAfterStatisticsChange) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations(false);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
  observations(true);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),10u);
  observations(false);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
  observations(true,true);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),6u);
}

TEST_F(EndpointSetCardinality, MissingPairMomentsRemainUnknownAndKnownEmptyRemainsZero) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations(true,false,false);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),4u);
  observations(true,false,true,false,true);
  EXPECT_EQ(estimator().estimateExtend(*extend(scan("a"),"a","b","p",Direction::FWD)),0u);
}

TEST_F(EndpointSetCardinality, ActualSetStatisticsStillWorkWhenParallelEdgesPreventInheritance) {
  fill("MATCH (a:A)-[:R]->(b:B) RETURN DISTINCT a,b");
  observations(true,true,true,true);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"a","c","r",Direction::FWD)),16u);
  EXPECT_EQ(estimator().estimateExtend(*extend(arrival(),"b","d","t",Direction::BWD)),10u);
}

TEST_F(EndpointSetCardinality, ExecutionCostUsesTypedCatalogRelationshipStatistics) {
  // A/B occupy catalog IDs 0/1. Pair's physical label 2 is R's catalog
  // ID, whereas Pair's own typed catalog table ID is 4. Only the tables
  // actually read by the query have observations here.
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"A","count":4},{"type_name":"B","count":4}],
    "edge_type_statistics":[{"type_name":"Pair","vertex_type_pair_statistics":[
      {"source_vertex":"A","destination_vertex":"B","count":4}]}]
  })json"));
  const auto read = extend(scan("a"),"a","b","p",Direction::FWD,4);
  ASSERT_EQ(read->getLabelIds().size(), 1u);
  ASSERT_EQ(read->getRel()->getTableIDs().size(), 1u);
  EXPECT_NE(read->getLabelIds().front(), read->getRel()->getTableIDs().front());
  EXPECT_EQ(read->getLabelIds(), rels.at("r")->getTableIDs());
  ASSERT_FALSE(context->getStatsManager()->hasTableCardinality(read->getLabelIds().front()));
  ASSERT_TRUE(context->getStatsManager()->hasTableCardinality(read->getRel()->getTableIDs().front()));
  const auto cost = queryCost("MATCH (a:A)-[:Pair]->(b:B) RETURN a,b");
  EXPECT_TRUE(cost.supported) << cost.reason;
  EXPECT_GT(cost.work, 0u);
}

TEST_F(EndpointSetCardinality, UnrelatedPhysicalLabelCollisionCannotSupplyMissingStatistics) {
  // Reverse the availability above: R is observed, Pair is unknown. The old
  // physical-label check accepted R's observation as evidence about Pair.
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"A","count":4},{"type_name":"B","count":4}],
    "edge_type_statistics":[{"type_name":"R","vertex_type_pair_statistics":[
      {"source_vertex":"A","destination_vertex":"B","count":4}]}]
  })json"));
  const auto read = extend(scan("a"),"a","b","p",Direction::FWD,4);
  ASSERT_EQ(read->getLabelIds(), rels.at("r")->getTableIDs());
  ASSERT_TRUE(context->getStatsManager()->hasTableCardinality(read->getLabelIds().front()));
  ASSERT_FALSE(context->getStatsManager()->hasTableCardinality(read->getRel()->getTableIDs().front()));
  const auto cost = queryCost("MATCH (a:A)-[:Pair]->(b:B) RETURN a,b");
  EXPECT_FALSE(cost.supported);
  EXPECT_NE(cost.reason.find("unavailable relationship cardinality statistics"), std::string::npos);
}

TEST_F(EndpointSetCardinality, ObservedEmptyTypedRelationshipStillHasValidCostEvidence) {
  metadata->updateStats(std::string(R"json({
    "vertex_type_statistics":[{"type_name":"A","count":4},{"type_name":"B","count":4}],
    "edge_type_statistics":[{"type_name":"Pair","vertex_type_pair_statistics":[
      {"source_vertex":"A","destination_vertex":"B","count":0}]}]
  })json"));
  LogicalPlan plan;
  plan.setLastOperator(extend(scan("a"),"a","b","p",Direction::FWD,0));
  const auto cost = estimateExecutionCost(plan, context.get());
  ASSERT_TRUE(cost.supported) << cost.reason;
  ASSERT_FALSE(cost.operators.empty());
  EXPECT_EQ(cost.operators.back().type, "EXTEND");
  EXPECT_EQ(cost.operators.back().outputRows, 0u);
  EXPECT_GT(cost.work, 0u);  // The nonempty source-node scan is still charged.
}

}  // namespace
}  // namespace neug::planner
