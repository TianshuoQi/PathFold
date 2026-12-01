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
#include "../maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;


bool PatternMaterializedIndex::RefreshEndpointPairJoin(
    PropertyGraph& graph, timestamp_t ts, UpdateTransaction* txn,
    size_t& evaluated_rows, size_t& written) {
  auto& r = *source_runtime_;
  if (!r.endpointPairJoin || !txn || !r.unsafeKeys.empty()) return false;
  const auto& join = *r.endpointPairJoin;
  const auto relation = graph.GetGenericOutgoingGraphView(
      join.source, join.destination, join.edge, ts);
  const auto target = graph.GetGenericOutgoingGraphView(
      join.source, join.destination, r.target, ts);
  std::vector<EdgeDataAccessor> values;
  for (const auto& name : join.values)
    values.push_back(graph.GetEdgeDataAccessor(join.source, join.destination, join.edge, name));
  const auto targetSchema = graph.schema().get_edge_schema(join.source, join.destination, r.target);
  const auto& names = targetSchema->property_names;
  if (names.size() != join.valueOf.size()) return false;
  std::vector<EdgeDataAccessor> stored;
  for (const auto& name : names)
    stored.push_back(graph.GetEdgeDataAccessor(join.source, join.destination, r.target, name));
  std::vector<GenericView> hops[2];
  std::shared_ptr<ColumnBase> ends[2];
  using SideCache = std::array<phmap::flat_hash_map<vid_t, std::vector<Property>>, 2>;
  for (size_t side = 0; side < 2; ++side) {
    for (const auto& hop : join.chains[side])
      hops[side].push_back(hop.forward
          ? graph.GetGenericOutgoingGraphView(hop.source, hop.destination, hop.edge, ts)
          : graph.GetGenericIncomingGraphView(hop.destination, hop.source, hop.edge, ts));
    const auto property = graph.schema().get_vertex_schema(join.ends[side])
                              ->get_property_index(join.endProperties[side]);
    if (property < 0) return false;
    ends[side] = graph.GetVertexPropertyColumn(join.ends[side], property);
    if (!ends[side]) return false;
  }
  // Bag of non-NULL end values reached from one key; one per walk.
  auto load = [&](SideCache& cache, size_t side, vid_t key) -> const std::vector<Property>* {
    auto [entry, inserted] = cache[side].try_emplace(key);
    if (inserted) {
      std::vector<vid_t> frontier{key}, next;
      for (const auto& view : hops[side]) {
        next.clear();
        for (auto vertex : frontier)
          for (auto neighbor : view.get_edges(vertex)) next.push_back(neighbor);
        if (next.size() > 4096) return nullptr;
        frontier.swap(next);
      }
      for (auto vertex : frontier) {
        auto value = ends[side]->get_prop(vertex);
        if (value.type() != DataTypeId::kEmpty) entry->second.push_back(value);
      }
    }
    return &entry->second;
  };
  auto expected = [&](size_t property, const std::vector<Property>& row) {
    const auto source = join.valueOf[property];
    return source >= 0 ? row[source]
         : source == -1 ? Property::from_int64(1)
                        : get_default_value(targetSchema->properties[property].id());
  };
  // Pairs sharing a source read its two adjacency lists once; workers take
  // whole sources, so each pair and stored edge belongs to one worker.
  std::vector<uint64_t> pairs(join.pendingPairs.begin(), join.pendingPairs.end());
  std::sort(pairs.begin(), pairs.end());
  using RelationEdge = decltype(relation.get_edges(vid_t{}).begin());
  using TargetEdge = decltype(target.get_edges(vid_t{}).begin());
  struct Output {
    SideCache cache;
    std::vector<std::pair<vid_t, int32_t>> removals, reverseRemovals;
    std::vector<std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>> updates;
    std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
    size_t evaluated = 0;
    bool ok = true;
  };
  const size_t workers = std::max<size_t>(
      1, std::min<size_t>(max_maintenance_workers_, pairs.size() / 8192));
  std::vector<size_t> bounds{0};
  for (size_t worker = 1; worker < workers; ++worker) {
    auto at = std::max(bounds.back(), pairs.size() * worker / workers);
    while (at > 0 && at < pairs.size() && (pairs[at] >> 32) == (pairs[at - 1] >> 32)) ++at;
    bounds.push_back(at);
  }
  bounds.push_back(pairs.size());
  std::vector<Output> outputs(workers);
  std::vector<std::exception_ptr> errors(workers);
  auto work = [&](size_t worker) {
    try {
      auto& out = outputs[worker];
      out.updates.resize(names.size());
      phmap::flat_hash_map<vid_t, std::pair<size_t, RelationEdge>> carriers;
      phmap::flat_hash_map<vid_t, std::pair<size_t, TargetEdge>> entries;
      for (size_t begin = bounds[worker]; begin < bounds[worker + 1] && out.ok;) {
        const auto source = vid_t(pairs[begin] >> 32);
        auto end = begin;
        while (end < bounds[worker + 1] && vid_t(pairs[end] >> 32) == source) ++end;
        if (!graph.IsValidLid(join.source, source, ts)) { out.ok = false; return; }
        carriers.clear();
        entries.clear();
        const auto adjacent = relation.get_edges(source);
        for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge)
          ++carriers.try_emplace(edge.get_vertex(), 0, edge).first->second.first;
        const auto current = target.get_edges(source);
        for (auto edge = current.begin(); edge != current.end(); ++edge)
          ++entries.try_emplace(edge.get_vertex(), 0, edge).first->second.first;
        for (auto i = begin; i < end; ++i) {
          const auto destination = vid_t(pairs[i]);
          // A pattern on one vertex could reuse a physical chain edge; keep
          // the source query's own semantics for it.
          if ((join.source == join.destination && source == destination) ||
              !graph.IsValidLid(join.destination, destination, ts)) { out.ok = false; return; }
          const auto carrier = carriers.find(destination);
          const size_t multiplicity = carrier == carriers.end() ? 0 : carrier->second.first;
          std::vector<Property> row;
          size_t rows = 0;
          if (multiplicity) {
            for (auto& accessor : values) row.push_back(accessor.get_data(carrier->second.second));
            const auto* left = load(out.cache, 0, source);
            const auto* right = left ? load(out.cache, 1, destination) : nullptr;
            if (!right) { out.ok = false; return; }
            for (const auto& a : *left)
              for (const auto& b : *right) rows += a == b;
            rows *= multiplicity;
          }
          const auto entry = entries.find(destination);
          const size_t present = entry == entries.end() ? 0 : entry->second.first;
          // Duplicate rows keep the general bag handling of the source refresh.
          if (rows > 1 || present > 1) { out.ok = false; return; }
          ++out.evaluated;
          if (present && !rows) {
            out.removals.emplace_back(source, entry->second.second.get_offset());
            out.reverseRemovals.emplace_back(destination, -1);
          } else if (present) {
            const auto& edge = entry->second.second;
            for (size_t property = 0; property < names.size(); ++property) {
              auto next = expected(property, row);
              if (stored[property].get_data(edge) != next)
                out.updates[property].emplace_back(source, destination, edge.get_offset(), std::move(next));
            }
          } else if (rows) {
            std::vector<Property> properties;
            for (size_t property = 0; property < names.size(); ++property)
              properties.push_back(expected(property, row));
            out.additions.emplace_back(source, destination, std::move(properties));
          }
        }
        begin = end;
      }
    } catch (...) {
      errors[worker] = std::current_exception();
    }
  };
  {
    std::vector<std::jthread> threads;
    for (size_t worker = 1; worker < workers; ++worker) threads.emplace_back(work, worker);
    work(0);
  }
  for (const auto& error : errors) if (error) std::rethrow_exception(error);
  std::vector<std::pair<vid_t, int32_t>> removals, reverseRemovals;
  std::vector<std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>> updates(names.size());
  std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
  for (auto& out : outputs) {
    if (!out.ok) return false;
    evaluated_rows += out.evaluated;
    removals.insert(removals.end(), out.removals.begin(), out.removals.end());
    reverseRemovals.insert(reverseRemovals.end(), out.reverseRemovals.begin(), out.reverseRemovals.end());
    for (size_t property = 0; property < names.size(); ++property)
      updates[property].insert(updates[property].end(), std::make_move_iterator(out.updates[property].begin()),
                               std::make_move_iterator(out.updates[property].end()));
    additions.insert(additions.end(), std::make_move_iterator(out.additions.begin()),
                     std::make_move_iterator(out.additions.end()));
  }
  if (!removals.empty()) {
    auto status = txn->BatchDeleteEdges(join.source, join.destination, r.target,
                                        removals, reverseRemovals);
    if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
  }
  written = removals.size() + additions.size();
  for (size_t property = 0; property < names.size(); ++property) {
    if (updates[property].empty()) continue;
    written += updates[property].size();
    if (!txn->UpdateEdgePropertyBatch(join.source, join.destination, r.target,
                                      targetSchema->get_property_index(names[property]),
                                      updates[property], max_maintenance_workers_))
      THROW_RUNTIME_ERROR("Endpoint pair property write failed");
  }
  if (!additions.empty()) {
    auto status = txn->BatchAddEdges(join.source, join.destination, r.target, additions);
    if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
  }
  return true;
}

}  // namespace neug
