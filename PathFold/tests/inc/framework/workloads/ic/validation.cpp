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
#include "framework/workloads/ic/validation.h"

#include <iostream>
#include <unordered_map>

namespace inc_test::ic {
bool validateIndependentCounts(neug::NeugDB& db, const IndexSpec& spec,
                               const std::string& stage) {
  if (spec.name != "ic_ic5" && spec.name != "ic_ic14") return true;
  auto& graph = db.graph();
  const auto& schema = db.schema();
  const auto person = schema.get_vertex_label_id("PERSON");
  const auto post = schema.get_vertex_label_id("POST");
  const auto creator = schema.get_edge_label_id("HASCREATOR");
  const bool weighted = spec.name == "ic_ic14";
  const auto source = weighted ? person : schema.get_vertex_label_id("FORUM");
  const auto target = schema.get_edge_label_id(weighted ? "KNOWS" : "HASMEMBER");
  const std::string column = weighted ? "ic14_weight_v2" : "postCount";
  const auto carriers = graph.GetGenericOutgoingGraphView(source, person, target, 0);
  const auto actual = graph.GetEdgeDataAccessor(source, person, target, column);
  auto key = [](neug::vid_t a, neug::vid_t b) { return (uint64_t(a) << 32) | b; };
  std::unordered_map<uint64_t, int64_t> counts, multiplicities;
  graph.GetVertexSet(source, 0).foreach_vertex([&](neug::vid_t a) {
    for (auto b : carriers.get_edges(a)) ++multiplicities[key(a, b)];
  });
  if (!weighted) {
    const auto contains = graph.GetGenericOutgoingGraphView(
        source, post, schema.get_edge_label_id("CONTAINEROF"), 0);
    const auto authors = graph.GetGenericOutgoingGraphView(post, person, creator, 0);
    graph.GetVertexSet(source, 0).foreach_vertex([&](neug::vid_t forum) {
      for (auto message : contains.get_edges(forum))
        for (auto author : authors.get_edges(message))
          if (multiplicities.contains(key(forum, author))) ++counts[key(forum, author)];
    });
  } else {
    const auto comment = schema.get_vertex_label_id("COMMENT");
    const auto reply = schema.get_edge_label_id("REPLYOF");
    const auto authors = graph.GetGenericOutgoingGraphView(comment, person, creator, 0);
    // Each physical reply contributes in both orientations. Count the two
    // creator relations independently, preserving their parallel edges.
    for (const auto destination : {post, comment}) {
      const auto replies = graph.GetGenericOutgoingGraphView(comment, destination, reply, 0);
      const auto other_authors = graph.GetGenericOutgoingGraphView(destination, person, creator, 0);
      const int64_t units = destination == post ? 2 : 1;
      graph.GetVertexSet(comment, 0).foreach_vertex([&](neug::vid_t message) {
        for (auto other : replies.get_edges(message)) {
          const auto left = authors.get_edges(message);
          const auto right = other_authors.get_edges(other);
          for (auto a = left.begin(); a != left.end(); ++a)
            for (auto b = right.begin(); b != right.end(); ++b) {
              // Within one MATCH, the same physical relationship cannot be
              // reused by both creator occurrences.
              if (destination == comment && message == other && a.get_offset() == b.get_offset()) continue;
              const auto forward = key(a.get_vertex(), b.get_vertex());
              const auto reverse = key(b.get_vertex(), a.get_vertex());
              if (multiplicities.contains(forward)) counts[forward] += units;
              if (multiplicities.contains(reverse)) counts[reverse] += units;
            }
        }
      });
    }
  }
  size_t checked = 0, mismatches = 0;
  graph.GetVertexSet(source, 0).foreach_vertex([&](neug::vid_t a) {
    const auto adjacent = carriers.get_edges(a);
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
      const auto pair = key(a, edge.get_vertex());
      const auto expected = counts[pair];
      const auto value = actual.get_data(edge);
      const bool equal = weighted
          ? value.type() == neug::DataTypeId::kDouble && value.as_double() == 0.5 * expected * multiplicities.at(pair)
          : value.type() == neug::DataTypeId::kInt64 && value.as_int64() == expected;
      ++checked;
      if (!equal && ++mismatches <= 10)
        std::cerr << "IC_ORACLE mismatch index=" << spec.name << " stage=" << stage
                  << " source=" << a << " destination=" << edge.get_vertex()
                  << " expected_units=" << expected << '\n';
    }
  });
  std::cout << "IC_ORACLE index=" << spec.name << " stage=" << stage
            << " checked=" << checked << " mismatches=" << mismatches << '\n';
  return mismatches == 0;
}
}
