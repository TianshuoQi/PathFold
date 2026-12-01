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
// Independent source-graph model for the BI TP integration verifier.
#pragma once

#include <rapidjson/document.h>

#include <algorithm>
#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/compiler/common/constants.h"
#include "neug/storages/graph/graph_interface.h"

namespace bi_validation {
using Vertex = std::pair<std::string, int64_t>;
using Edge = std::tuple<Vertex, std::string, Vertex>;
using Properties = std::vector<std::string>;
using Focus = std::map<std::string, std::set<int64_t>>;

inline void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
}
inline std::string upper(std::string value) {
  std::transform(value.begin(), value.end(), value.begin(), ::toupper);
  return value;
}
inline std::string name(const Vertex& vertex) {
  return vertex.first + ":" + std::to_string(vertex.second);
}
inline std::string name(const Edge& edge) {
  return name(std::get<0>(edge)) + "-" + std::get<1>(edge) + "->" +
         name(std::get<2>(edge));
}
inline std::string canonical(const neug::Property& value) {
  return std::to_string(static_cast<int>(value.type())) + ":" +
         value.to_string();
}

struct SourceScope {
  std::set<Vertex> vertices;
  std::set<Edge> edges;
};

struct SourceState {
  std::map<Vertex, Properties> vertices;
  std::map<Edge, std::multiset<Properties>> edges;
  bool operator==(const SourceState&) const = default;
};

class SourceModel {
 public:
  explicit SourceModel(const rapidjson::Value& targets) {
    for (const auto& target : targets.GetArray()) {
      const auto table = upper(target["table"].GetString());
      if (target["derived"].GetBool())
        derived_.insert(table);
      for (const auto& column : target["columns"].GetArray())
        columns_[table].insert(column.GetString());
    }
  }

  SourceScope scope(const neug::StorageReadInterface& reader,
                    const rapidjson::Value& operations) const {
    SourceScope result;
    const auto& schema = reader.schema();
    for (const auto& op : operations.GetArray()) {
      const std::string action = op["op"].GetString();
      if (action == "insert_edge" || action == "delete_edge") {
        Vertex src{upper(op["src_label"].GetString()), op["src"].GetInt64()};
        Vertex dst{upper(op["dst_label"].GetString()), op["dst"].GetInt64()};
        result.vertices.insert(src);
        result.vertices.insert(dst);
        result.edges.emplace(src, upper(op["label"].GetString()), dst);
        continue;
      }
      Vertex vertex{upper(op["label"].GetString()), op["id"].GetInt64()};
      result.vertices.insert(vertex);
      if (action != "delete_vertex")
        continue;
      const auto label = schema.get_vertex_label_id(vertex.first);
      neug::vid_t vid;
      if (!reader.GetVertexIndex(
              label, neug::Property::from_int64(vertex.second), vid))
        continue;
      // Only a deleted vertex needs its entire incident source neighborhood.
      // Ordinary edge endpoints such as a country can have millions of edges.
      for (auto other : schema.get_vertex_label_ids())
        for (auto edge : schema.get_edge_label_ids()) {
          const auto relation = upper(schema.get_edge_label_name(edge));
          if (derived_.contains(relation))
            continue;
          for (bool outgoing : {true, false}) {
            const auto src = outgoing ? label : other;
            const auto dst = outgoing ? other : label;
            if (!schema.exist(src, dst, edge))
              continue;
            auto view =
                outgoing ? reader.GetGenericOutgoingGraphView(src, dst, edge)
                         : reader.GetGenericIncomingGraphView(dst, src, edge);
            auto edges = view.get_edges(vid);
            for (auto it = edges.begin(); it != edges.end(); ++it) {
              Vertex neighbor{
                  upper(schema.get_vertex_label_name(other)),
                  reader.GetVertexId(other, it.get_vertex()).as_int64()};
              result.vertices.insert(neighbor);
              result.edges.emplace(outgoing ? vertex : neighbor, relation,
                                   outgoing ? neighbor : vertex);
            }
          }
        }
    }
    return result;
  }

  SourceState capture(const neug::StorageReadInterface& reader,
                      const SourceScope& scope) const {
    SourceState result;
    std::map<Edge, std::multiset<Properties>> incoming;
    const auto& schema = reader.schema();
    for (const auto& vertex : scope.vertices) {
      auto label = schema.get_vertex_label_id(vertex.first);
      neug::vid_t vid;
      if (!reader.GetVertexIndex(
              label, neug::Property::from_int64(vertex.second), vid))
        continue;
      Properties values;
      const auto names = schema.get_vertex_property_names(label);
      for (size_t p = 0; p < names.size(); ++p)
        if (isSource(vertex.first, names[p]))
          values.push_back(names[p] + "=" +
                           canonical(reader.GetVertexProperty(label, vid, p)));
      result.vertices.emplace(vertex, std::move(values));
    }
    // Group requests so a high-degree adjacency list is scanned once per
    // direction/table, retaining only the requested endpoint pairs in memory.
    using Scan = std::tuple<Vertex, std::string, std::string, bool>;
    std::map<Scan, std::set<int64_t>> scans;
    for (const auto& [src, relation, dst] : scope.edges) {
      scans[{src, dst.first, relation, true}].insert(dst.second);
      scans[{dst, src.first, relation, false}].insert(src.second);
    }
    for (const auto& [scan, neighborIds] : scans) {
      const auto& [vertex, otherName, relation, outgoing] = scan;
      auto label = schema.get_vertex_label_id(vertex.first);
      auto other = schema.get_vertex_label_id(otherName);
      auto edge = schema.get_edge_label_id(relation);
      neug::vid_t vid;
      if (!reader.GetVertexIndex(
              label, neug::Property::from_int64(vertex.second), vid))
        continue;
      std::map<neug::vid_t, int64_t> requested;
      for (auto oid : neighborIds) {
        neug::vid_t neighbor;
        if (reader.GetVertexIndex(other, neug::Property::from_int64(oid),
                                  neighbor))
          requested.emplace(neighbor, oid);
      }
      const auto src = outgoing ? label : other;
      const auto dst = outgoing ? other : label;
      auto view = outgoing ? reader.GetGenericOutgoingGraphView(src, dst, edge)
                           : reader.GetGenericIncomingGraphView(dst, src, edge);
      auto edges = view.get_edges(vid);
      const auto names = schema.get_edge_property_names(src, dst, edge);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        require(reader.IsValidVertex(other, it.get_vertex()),
                "Source edge points to a deleted vertex from " + name(vertex) +
                    " via " + relation);
        auto found = requested.find(it.get_vertex());
        if (found == requested.end())
          continue;
        Vertex neighbor{otherName, found->second};
        Edge key{outgoing ? vertex : neighbor, relation,
                 outgoing ? neighbor : vertex};
        Properties properties;
        for (size_t p = 0; p < names.size(); ++p)
          if (isSource(relation, names[p]))
            properties.push_back(
                names[p] + "=" +
                canonical(reader.GetEdgeDataAccessor(src, dst, edge, p)
                              .get_data(it)));
        (outgoing ? result.edges : incoming)[key].insert(std::move(properties));
      }
    }
    require(result.edges == incoming,
            "Source incoming/outgoing adjacency mismatch");
    return result;
  }

  SourceState expectedAfter(SourceState state, const neug::Schema& schema,
                            const rapidjson::Value& operations) const {
    for (const auto& op : operations.GetArray()) {
      const std::string action = op["op"].GetString();
      if (action == "insert_vertex" || action == "delete_vertex") {
        const Vertex vertex{upper(op["label"].GetString()),
                            op["id"].GetInt64()};
        if (action == "insert_vertex") {
          require(!state.vertices.contains(vertex),
                  "Source model duplicate vertex: " + name(vertex));
          state.vertices.emplace(vertex, operationProperties(schema, op, true));
        } else {
          require(state.vertices.erase(vertex) == 1,
                  "Source model missing vertex: " + name(vertex));
          std::erase_if(state.edges, [&](const auto& item) {
            return std::get<0>(item.first) == vertex ||
                   std::get<2>(item.first) == vertex;
          });
        }
      } else {
        const Vertex src{upper(op["src_label"].GetString()),
                         op["src"].GetInt64()};
        const Vertex dst{upper(op["dst_label"].GetString()),
                         op["dst"].GetInt64()};
        const Edge edge{src, upper(op["label"].GetString()), dst};
        require(state.vertices.contains(src) && state.vertices.contains(dst),
                "Source model missing endpoint: " + name(edge));
        if (action == "insert_edge") {
          // UpdateTransaction::AddEdge permits bags, including equal payloads.
          state.edges[edge].insert(operationProperties(schema, op, false));
        } else {
          require(action == "delete_edge",
                  "Unknown source operation: " + action);
          // The API deletes all matching parallel edges for this endpoint pair.
          require(state.edges.erase(edge) == 1,
                  "Source model missing edge: " + name(edge));
        }
      }
    }
    return state;
  }

  static size_t differences(const SourceState& expected,
                            const SourceState& actual,
                            std::vector<std::string>& details) {
    size_t count = 0;
    auto note = [&](const std::string& value) {
      ++count;
      if (details.size() < 20)
        details.push_back(value);
    };
    for (const auto& [vertex, values] : expected.vertices)
      if (!actual.vertices.contains(vertex))
        note("missing source vertex " + name(vertex));
      else if (actual.vertices.at(vertex) != values) {
        auto format = [](const Properties& properties) {
          std::string text = "[";
          for (const auto& value : properties)
            text += value + ";";
          return text + "]";
        };
        note("different source vertex " + name(vertex) + " expected=" +
             format(values) + " actual=" + format(actual.vertices.at(vertex)));
      }
    for (const auto& [vertex, values] : actual.vertices)
      if (!expected.vertices.contains(vertex))
        note("unexpected source vertex " + name(vertex));
    for (const auto& [edge, values] : expected.edges)
      if (!actual.edges.contains(edge) || actual.edges.at(edge) != values)
        note("missing or different source edge " + name(edge));
    for (const auto& [edge, values] : actual.edges)
      if (!expected.edges.contains(edge))
        note("unexpected source edge " + name(edge));
    return count;
  }

 private:
  bool isSource(const std::string& table, const std::string& column) const {
    if (column.starts_with(
            neug::common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX))
      return false;
    auto found = columns_.find(table);
    return found == columns_.end() || !found->second.contains(column);
  }

  Properties operationProperties(const neug::Schema& schema,
                                 const rapidjson::Value& op,
                                 bool vertex) const {
    const auto table = upper(op["label"].GetString());
    const auto src = schema.get_vertex_label_id(
        op[vertex ? "label" : "src_label"].GetString());
    const auto dst =
        vertex ? 0 : schema.get_vertex_label_id(op["dst_label"].GetString());
    const auto edge =
        vertex ? 0 : schema.get_edge_label_id(op["label"].GetString());
    const auto names = vertex ? schema.get_vertex_property_names(src)
                              : schema.get_edge_property_names(src, dst, edge);
    const auto types = vertex ? schema.get_vertex_properties(src)
                              : schema.get_edge_properties(src, dst, edge);
    auto values = vertex
                      ? schema.get_vertex_default_property_values(src)
                      : schema.get_edge_default_property_values(src, dst, edge);
    if (op.HasMember("properties"))
      for (const auto& member : op["properties"].GetObject()) {
        const auto found =
            std::find(names.begin(), names.end(), member.name.GetString());
        require(
            found != names.end() && isSource(table, member.name.GetString()),
            "Source model unknown or materialized property: " + table + "." +
                member.name.GetString());
        const auto p = found - names.begin();
        values[p] =
            types[p].id() == neug::DataTypeId::kVarchar
                ? neug::Property::from_string_view(member.value.GetString())
                : neug::parse_property_from_string(types[p].id(),
                                                   member.value.GetString());
      }
    Properties result;
    for (size_t p = 0; p < names.size(); ++p)
      if (isSource(table, names[p]))
        result.push_back(names[p] + "=" + canonical(values[p]));
    return result;
  }

  std::set<std::string> derived_;
  std::map<std::string, std::set<std::string>> columns_;
};
}  // namespace bi_validation
