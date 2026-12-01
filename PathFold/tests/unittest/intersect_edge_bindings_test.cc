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
// Force multi-input physical intersections independently of planner choices.
#include <gtest/gtest.h>
#include <unistd.h>

#include <cstring>
#include <filesystem>
#include <map>
#include <set>
#include <stdexcept>
#include <tuple>
#include <vector>

#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/operators/retrieve/intersect.h"
#include "neug/execution/execute/ops/retrieve/intersect.h"
#include "neug/execution/utils/params.h"
#include "neug/storages/graph/property_graph.h"

namespace neug::execution {
namespace {
constexpr int kNeighbor = 20;
constexpr int kInputRow = 30;

int64_t weight(const EdgeRecord& edge) {
  int64_t value;
  std::memcpy(&value, edge.prop, sizeof(value));
  return value;
}

class KeepNeighbor : public VertexExprBase {
 public:
  const DataType& type() const override { return type_; }
  Value eval_vertex(label_t label, vid_t vertex) const override {
    return Value::BOOLEAN(label == 0 && vertex == 3);
  }

 private:
  const DataType type_{DataType::BOOLEAN};
};

class KeepWeight : public EdgeExprBase {
 public:
  const DataType& type() const override { return type_; }
  Value eval_edge(const LabelTriplet&, vid_t, vid_t,
                  const void* payload) const override {
    int64_t value;
    std::memcpy(&value, payload, sizeof(value));
    // A NULL predicate result must also reject a binding.
    return value == 7 ? Value(DataType::BOOLEAN) : Value::BOOLEAN(value >= 10);
  }

 private:
  const DataType type_{DataType::BOOLEAN};
};

class IntersectEdgeBindings : public ::testing::Test {
 protected:
  void SetUp() override {
    char temporary[] = "/tmp/neug-intersect-edges-XXXXXX";
    ASSERT_NE(mkdtemp(temporary), nullptr);
    directory = temporary;
    Schema schema;
    schema.AddVertexLabel("P", {}, {}, {{DataTypeId::kInt64, "id", 0}});
    schema.AddVertexLabel("Q", {}, {}, {{DataTypeId::kInt64, "id", 0}});
    schema.AddEdgeLabel("P", "P", "R", {DataTypeId::kInt64}, {"w"});
    schema.AddEdgeLabel("P", "Q", "S", {DataTypeId::kInt64}, {"w"});
    graph.Open(schema, directory, 1);
    for (label_t label = 0; label < 2; ++label) {
      for (vid_t vertex = 0; vertex < 7; ++vertex) {
        vid_t id;
        ASSERT_TRUE(graph.AddVertex(label, Property::from_int64(vertex), {}, id,
                                    0).ok());
        ASSERT_EQ(id, vertex);
      }
    }
    add_edges({0, 0, 0}, {{0, 3, 2}, {0, 3, 2}, {1, 3, 7}, {1, 3, 11},
                         {1, 3, 13}, {2, 3, 17}, {2, 3, 19}, {4, 3, 43},
                         {4, 3, 47}, {3, 3, 23}, {3, 0, 29}, {0, 4, 31},
                         {1, 4, 37}, {2, 5, 41}});
    add_edges({0, 1, 1}, {{0, 3, 53}, {0, 3, 59}, {1, 3, 61},
                         {2, 3, 67}, {4, 3, 71}});
  }

  void TearDown() override {
    graph.Clear();
    if (!directory.empty()) {
      std::filesystem::remove_all(directory);
    }
  }

  void add_edges(LabelTriplet label,
                 const std::vector<std::tuple<vid_t, vid_t, int64_t>>& rows) {
    std::vector<vid_t> sources, destinations;
    std::vector<std::vector<Property>> properties;
    for (const auto& [source, destination, value] : rows) {
      sources.push_back(source);
      destinations.push_back(destination);
      properties.push_back({Property::from_int64(value)});
    }
    graph.get_edge_table(label.src_label, label.dst_label, label.edge_label)
        .BatchAddEdges(sources, destinations, properties);
  }

  static std::vector<EdgeExpandParams> expansions(
      size_t count, bool multiple_labels = false) {
    std::vector<EdgeExpandParams> result(count);
    for (size_t branch = 0; branch < count; ++branch) {
      result[branch].v_tag = branch;
      result[branch].alias = -1;
      result[branch].dir = Direction::kOut;
      result[branch].is_optional = false;
      result[branch].labels = {{0, 0, 0}};
      if (multiple_labels) {
        result[branch].labels.emplace_back(0, 1, 1);
      }
    }
    return result;
  }

  static Context input(size_t branches,
                        const std::vector<std::vector<vid_t>>& rows) {
    Context context;
    for (size_t branch = 0; branch < branches; ++branch) {
      MLVertexColumnBuilder column;
      for (const auto& row : rows) {
        column.push_back_opt({0, row.at(branch)});
      }
      context.set(branch, column.finish());
    }
    MLVertexColumnBuilder original_rows;
    for (size_t row = 0; row < rows.size(); ++row) {
      original_rows.push_back_opt({0, static_cast<vid_t>(row)});
    }
    context.set(kInputRow, original_rows.finish());
    return context;
  }

  Context evaluate(const std::vector<EdgeExpandParams>& eeps,
                    const std::vector<int>& aliases, Context&& context) {
    physical::PhysicalPlan plan;
    auto* intersect = plan.add_plan()->mutable_opr()->mutable_intersect();
    intersect->set_key(kNeighbor);
    ContextMeta meta;
    meta.set(kInputRow, DataType::VERTEX);
    for (size_t branch = 0; branch < eeps.size(); ++branch) {
      const auto& eep = eeps[branch];
      meta.set(eep.v_tag, DataType::VERTEX);
      auto* subplan = intersect->add_sub_plans();
      auto* physical_edge = subplan->add_plan();
      auto* edge = physical_edge->mutable_opr()->mutable_edge();
      edge->mutable_v_tag()->set_value(eep.v_tag);
      edge->set_direction(static_cast<physical::EdgeExpand_Direction>(eep.dir));
      edge->set_expand_opt(aliases[branch] == -1 ? physical::EdgeExpand::VERTEX
                                                : physical::EdgeExpand::EDGE);
      edge->mutable_alias()->set_value(aliases[branch] == -1 ? kNeighbor
                                                            : aliases[branch]);
      auto* type = physical_edge->add_meta_data()->mutable_type()
                       ->mutable_graph_type();
      type->set_element_opt(common::GraphDataType::EDGE);
      for (const auto& label : eep.labels) {
        auto* output = type->add_graph_data_type()->mutable_label();
        output->set_label(label.edge_label);
        output->mutable_src_label()->set_value(label.src_label);
        output->mutable_dst_label()->set_value(label.dst_label);
      }
      if (aliases[branch] != -1) {
        auto* vertex = subplan->add_plan()->mutable_opr()->mutable_vertex();
        vertex->set_opt(physical::GetV::OTHER);
        vertex->mutable_tag()->set_value(aliases[branch]);
        vertex->mutable_alias()->set_value(kNeighbor);
      }
    }
    ops::IntersectOprBuilder builder;
    auto built = builder.Build(graph.schema(), meta, plan, 0);
    if (!built) {
      throw std::runtime_error(built.error().ToString());
    }
    EXPECT_EQ(built->second.get(kNeighbor), DataType::VERTEX);
    for (const int alias : aliases) {
      if (alias != -1) {
        EXPECT_EQ(built->second.get(alias), DataType::EDGE);
      }
    }
    StorageReadInterface reader(graph, MAX_TIMESTAMP);
    auto result = built->first->Eval(reader, {}, std::move(context), nullptr);
    if (!result) {
      throw std::runtime_error(result.error().ToString());
    }
    return std::move(result).value();
  }

  static const IEdgeColumn& edges(const Context& context, int alias) {
    return dynamic_cast<const IEdgeColumn&>(*context.get(alias));
  }
  static const IVertexColumn& vertices(const Context& context, int alias) {
    return dynamic_cast<const IVertexColumn&>(*context.get(alias));
  }
  PropertyGraph graph;
  std::string directory;
};

TEST_F(IntersectEdgeBindings, EmptyContextBuildsAndPreservesColumnTypes) {
  auto result = evaluate(expansions(3), {-1, -1, 10}, input(3, {}));
  EXPECT_EQ(result.row_num(), 0);
  EXPECT_EQ(edges(result, 10).size(), 0);
  EXPECT_EQ(vertices(result, kNeighbor).size(), 0);
  EXPECT_EQ(vertices(result, kInputRow).size(), 0);
}

TEST_F(IntersectEdgeBindings, AnyEmptyBranchProducesNoBindings) {
  const std::vector<std::vector<vid_t>> rows{{6, 1, 2}, {0, 6, 2}, {0, 1, 6}};
  auto result = evaluate(expansions(3), {10, 11, 12}, input(3, rows));
  EXPECT_EQ(result.row_num(), 0);
  for (int alias = 10; alias <= 12; ++alias) {
    EXPECT_EQ(edges(result, alias).size(), 0);
  }
}

TEST_F(IntersectEdgeBindings, AnonymousBranchesMultiplyRetainedEdgeAndContext) {
  const std::vector<std::vector<vid_t>> rows{{0, 1, 2}, {1, 0, 2}, {0, 6, 2}};
  auto result = evaluate(expansions(3), {-1, -1, 10}, input(3, rows));
  ASSERT_EQ(result.row_num(), 24);
  std::map<std::pair<vid_t, int64_t>, size_t> frequencies;
  std::set<EdgeRecord> entities;
  int64_t sum = 0;
  for (size_t row = 0; row < result.row_num(); ++row) {
    const auto input_row = vertices(result, kInputRow).get_vertex(row).vid_;
    ASSERT_LT(input_row, 2);
    for (int branch = 0; branch < 3; ++branch) {
      EXPECT_EQ(vertices(result, branch).get_vertex(row).vid_,
                rows[input_row][branch]);
    }
    EXPECT_EQ(vertices(result, kNeighbor).get_vertex(row), VertexRecord(0, 3));
    const auto edge = edges(result, 10).get_edge(row);
    EXPECT_EQ(edge.src, 2);
    EXPECT_EQ(edge.dst, 3);
    EXPECT_GE(edge.oe_offset, 0);
    ++frequencies[{input_row, weight(edge)}];
    sum += weight(edge);
    entities.insert(edge);
  }
  EXPECT_EQ(entities.size(), 2);
  EXPECT_EQ(sum, 432);
  ASSERT_EQ(frequencies.size(), 4);
  for (const auto& entry : frequencies) {
    EXPECT_EQ(entry.second, 6);
  }
}

TEST_F(IntersectEdgeBindings, FourBranchesPreserveTypedNeighborsAndEveryIdentity) {
  auto result = evaluate(expansions(4, true), {10, 11, 12, 13},
                          input(4, {{0, 1, 2, 4}}));
  ASSERT_EQ(result.row_num(), 26);  // 2*3*2*2 for P:3, 2*1*1*1 for Q:3.
  std::map<label_t, size_t> labels;
  std::set<std::vector<EdgeRecord>> bindings;
  std::set<EdgeRecord> first_branch_entities;
  for (size_t row = 0; row < result.row_num(); ++row) {
    const auto neighbor = vertices(result, kNeighbor).get_vertex(row);
    EXPECT_EQ(neighbor.vid_, 3);
    ++labels[neighbor.label_];
    std::vector<EdgeRecord> tuple;
    for (int branch = 0; branch < 4; ++branch) {
      const auto edge = edges(result, 10 + branch).get_edge(row);
      EXPECT_EQ(edge.end_node(), neighbor);
      EXPECT_EQ(edge.start_node(), vertices(result, branch).get_vertex(row));
      EXPECT_GE(edge.oe_offset, 0);
      tuple.push_back(edge);
    }
    bindings.insert(tuple);
    first_branch_entities.insert(tuple[0]);
  }
  EXPECT_EQ(labels[0], 24);
  EXPECT_EQ(labels[1], 2);
  EXPECT_EQ(bindings.size(), 26);
  // Two equal-payload P edges remain different entities, plus two Q edges.
  EXPECT_EQ(first_branch_entities.size(), 4);
}

TEST_F(IntersectEdgeBindings, BothDirectionsAndSelfLoopsKeepTraversalAndIdentity) {
  auto eeps = expansions(3);
  eeps[0].dir = Direction::kBoth;
  eeps[1].dir = Direction::kIn;
  auto result = evaluate(eeps, {10, 11, 12}, input(3, {{3, 3, 3}}));
  ASSERT_EQ(result.row_num(), 8);
  size_t loops = 0;
  std::set<EdgeRecord> loop_entities;
  std::set<EdgeRecord> incoming_parallel;
  std::set<Direction> loop_directions;
  for (size_t row = 0; row < result.row_num(); ++row) {
    const auto neighbor = vertices(result, kNeighbor).get_vertex(row);
    const auto left = edges(result, 10).get_edge(row);
    const auto incoming = edges(result, 11).get_edge(row);
    const auto outgoing = edges(result, 12).get_edge(row);
    EXPECT_EQ(incoming.dir, Direction::kIn);
    EXPECT_EQ(outgoing.dir, Direction::kOut);
    if (neighbor.vid_ == 3) {
      ++loops;
      EXPECT_EQ(left, incoming);
      EXPECT_EQ(incoming, outgoing);
      loop_entities.insert(left);
      loop_directions.insert(left.dir);
    } else {
      EXPECT_EQ(neighbor, VertexRecord(0, 0));
      incoming_parallel.insert(incoming);
      if (left.dir == Direction::kOut) {
        EXPECT_EQ(left, outgoing);
      }
    }
  }
  EXPECT_EQ(loops, 2);  // BOTH's two incidences of the one self-loop.
  EXPECT_EQ(loop_entities.size(), 1);
  EXPECT_EQ(loop_directions.size(), 2);
  EXPECT_EQ(incoming_parallel.size(), 2);
}

TEST_F(IntersectEdgeBindings, EveryBranchAppliesVertexAndEdgePredicates) {
  auto eeps = expansions(3, true);
  std::vector<EdgeAndNbrPredicate> predicates;
  predicates.emplace_back(std::make_unique<KeepNeighbor>(), nullptr);
  predicates.emplace_back(nullptr, std::make_unique<KeepWeight>());
  predicates.emplace_back(nullptr, nullptr);
  StorageReadInterface reader(graph, MAX_TIMESTAMP);
  auto result = Intersect::Multiple_Intersect_With_Edge(
      reader, {}, input(3, {{0, 1, 2}}), std::move(predicates), eeps,
      kNeighbor, {10, 11, 12});
  ASSERT_TRUE(result.has_value());
  ASSERT_EQ(result->row_num(), 8);
  for (size_t row = 0; row < result->row_num(); ++row) {
    EXPECT_EQ(vertices(*result, kNeighbor).get_vertex(row), VertexRecord(0, 3));
    EXPECT_GE(weight(edges(*result, 11).get_edge(row)), 10);
  }
}
}  // namespace
}  // namespace neug::execution
