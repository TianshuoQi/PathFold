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
// Real immutable and mixed-direction CSRs must expose the same entity key
// through either traversal, including parallel equal-payload occurrences.
#include <gtest/gtest.h>
#include <unistd.h>
#include <filesystem>
#include <map>
#include <set>
#include <string>
#include <vector>

#include "neug/execution/common/edge_identity.h"
#include "neug/execution/common/types/value.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/utils/encoder.h"

namespace neug::execution {
namespace {
class RelationshipImmutableIdentity : public ::testing::Test {
 protected:
  void SetUp() override {
    char temporary[] = "/tmp/neug-immutable-identity-XXXXXX";
    ASSERT_NE(mkdtemp(temporary), nullptr);
    directory = temporary;
    Schema schema;
    schema.AddVertexLabel("P", {}, {}, {{DataTypeId::kInt64, "id", 0}});
    for (const bool outgoing : {false, true}) {
      for (const bool incoming : {false, true}) {
        for (const std::string kind : {"R", "E", "U", "S"}) {
          const auto name =
              kind + std::to_string(outgoing) + std::to_string(incoming);
          std::vector<DataType> types;
          std::vector<std::string> names;
          if (kind != "E") {
            types.emplace_back(kind == "U" ? DataTypeId::kVarchar
                                           : DataTypeId::kInt64);
            names.emplace_back("w");
          }
          const auto strategy =
              kind == "S" ? EdgeStrategy::kSingle : EdgeStrategy::kMultiple;
          schema.AddEdgeLabel("P", "P", name, types, names, {}, strategy,
                              strategy, outgoing, incoming);
        }
      }
    }
    graph.Open(schema, directory, 1);
    for (vid_t id = 0; id < 3; ++id) {
      vid_t lid;
      ASSERT_TRUE(
          graph.AddVertex(0, Property::from_int64(id + 1), {}, lid, 0).ok());
      ASSERT_EQ(lid, id);
    }
    for (label_t label = 0; label < schema.edge_label_frontier(); ++label) {
      const auto name = schema.get_edge_label_name(label);
      const bool single = name[0] == 'S';
      const std::vector<vid_t> sources =
          single ? std::vector<vid_t>{0, 1, 2} : std::vector<vid_t>{0, 0, 0, 1};
      const std::vector<vid_t> destinations =
          single ? std::vector<vid_t>{1, 0, 2} : std::vector<vid_t>{1, 1, 0, 0};
      std::vector<std::vector<Property>> properties(sources.size());
      for (auto& row : properties) {
        if (name[0] == 'U')
          row.push_back(Property::from_string_view("same"));
        else if (name[0] != 'E')
          row.push_back(Property::from_int64(5));
      }
      auto& table = graph.get_edge_table(0, 0, label);
      if (name[0] == 'E')
        table.BatchAddEmptyEdges(sources, destinations, nullptr, nullptr, nullptr);
      else
        table.BatchAddEdges(sources, destinations, properties);
      // Exercise the supported mixed representations with an actual nonzero
      // timestamp on the mutable side; immutable entries have no such field.
      for (const bool outgoing : {false, true}) {
        const auto view = outgoing
                              ? graph.GetGenericOutgoingGraphView(0, 0, label)
                              : graph.GetGenericIncomingGraphView(0, 0, label);
        const auto meta = schema.get_edge_schema(0, 0, label);
        for (vid_t vertex = 0; vertex < 3; ++vertex) {
          const auto adjacent = view.get_edges(vertex);
          for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
            ASSERT_EQ(edge.get_timestamp_ptr() != nullptr,
                      outgoing ? meta->oe_mutable : meta->ie_mutable);
            if (edge.get_timestamp_ptr())
              *const_cast<timestamp_t*>(edge.get_timestamp_ptr()) =
                  meta->oe_mutable && meta->ie_mutable ? 0 : 7;
          }
        }
      }
    }
  }

  void TearDown() override {
    graph.Clear();
    if (!directory.empty())
      std::filesystem::remove_all(directory);
  }

  static std::vector<char> key(const EdgeRecord& edge) {
    std::vector<char> bytes;
    Encoder encoder(bytes);
    encode_value(Value::EDGE(edge), encoder);
    return bytes;
  }

  void check(char kind, size_t per_table) {
    StorageReadInterface reader(graph, MAX_TIMESTAMP);
    CanonicalEdgeIdentityResolver resolver(reader);
    std::set<EdgeRecord> entities;
    std::set<std::vector<char>> keys;
    size_t traversals = 0;
    for (label_t label = 0; label < graph.schema().edge_label_frontier();
         ++label) {
      if (graph.schema().get_edge_label_name(label)[0] != kind)
        continue;
      std::map<std::tuple<vid_t, vid_t, int32_t>, EdgeRecord> outgoing_entities;
      for (const auto direction : {Direction::kOut, Direction::kIn}) {
        const auto view = direction == Direction::kOut
                              ? reader.GetGenericOutgoingGraphView(0, 0, label)
                              : reader.GetGenericIncomingGraphView(0, 0, label);
        for (vid_t vertex = 0; vertex < 3; ++vertex) {
          const auto adjacent = view.get_edges(vertex);
          for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
            EdgeRecord edge;
            edge.label = {0, 0, label};
            edge.src = direction == Direction::kOut ? vertex : it.get_vertex();
            edge.dst = direction == Direction::kOut ? it.get_vertex() : vertex;
            edge.prop = it.get_data_ptr();
            edge.dir = direction;
            edge.oe_offset = resolver.outgoing_offset(edge.label, edge.src,
                                                      edge.dst, direction, it);
            edge.ie_offset = direction == Direction::kIn ? it.get_offset() : -1;
            const auto position =
                std::make_tuple(edge.src, edge.dst, edge.oe_offset);
            if (direction == Direction::kOut) {
              ASSERT_TRUE(outgoing_entities.emplace(position, edge).second);
            } else {
              ASSERT_EQ(outgoing_entities.count(position), 1);
              EXPECT_EQ(edge, outgoing_entities.at(position));
              EXPECT_EQ(key(edge), key(outgoing_entities.at(position)));
            }
            entities.insert(edge);
            keys.insert(key(edge));
            ++traversals;
          }
        }
      }
      EXPECT_EQ(outgoing_entities.size(), per_table);
    }
    // Both physical encodings and EdgeRecord equality deduplicate direction,
    // preserve same-property parallel edges, and separate different tables.
    EXPECT_EQ(traversals, per_table * 4 * 2);
    EXPECT_EQ(entities.size(), per_table * 4);
    EXPECT_EQ(keys.size(), entities.size());
  }

  PropertyGraph graph;
  std::string directory;
};

TEST_F(RelationshipImmutableIdentity, BundledParallelEdgesAndSelfLoops) {
  check('R', 4);
}
TEST_F(RelationshipImmutableIdentity, PropertyFreeParallelEdgesAndSelfLoops) {
  check('E', 4);
}
TEST_F(RelationshipImmutableIdentity, UnbundledParallelEdgesAndSelfLoops) {
  check('U', 4);
}
TEST_F(RelationshipImmutableIdentity, SingleImmutableAndMixedRepresentations) {
  check('S', 3);
}
}  // namespace
}  // namespace neug::execution
