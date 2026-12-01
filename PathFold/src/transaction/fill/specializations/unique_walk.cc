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


void PatternMaterializedIndex::prepareUniqueWalk(const FillIndexAuxInfo& aux) {
  unique_walk_.reset();
  if (fill_type_ != static_cast<uint8_t>(FillEntryType::REL) ||
      anchor_edge_pos_ != UINT32_MAX || !aggregate_columns_.empty() ||
      !row_count_column_.empty() || predicate_expr_ ||
      pattern_ir_.nodesInfo.size() != 3 || pattern_ir_.relsInfo.size() != 2 ||
      path_edges_.size() != 2 || node_all_labels_.size() != 3 ||
      anchor_src_pos_ >= 3 || anchor_dst_pos_ >= 3 ||
      anchor_src_pos_ == anchor_dst_pos_)
    return;
  // The merged PatternIR keeps no hop bounds; accept only the unbounded
  // walk *0.. of a source without filters.
  std::string text;
  for (unsigned char c : aux.getSourceQuery())
    if (!std::isspace(c) && c != '`') text += static_cast<char>(std::toupper(c));
  const auto star = text.find('*');
  if (star == std::string::npos || text.find('*', star + 1) != std::string::npos ||
      text.find("WHERE") != std::string::npos)
    return;
  const auto bounds = text.substr(star, text.find(']', star) - star);
  if (bounds != "*0.." && bounds != "*0..4294967295") return;
  size_t walk = 2, step = 2;
  for (size_t i = 0; i < 2; ++i)
    (pattern_ir_.relsInfo[i].relType == common::QueryRelType::NON_RECURSIVE ? step : walk) = i;
  if (walk == 2 || step == 2) return;
  const auto& R = pattern_ir_.relsInfo[walk];
  const auto& S = pattern_ir_.relsInfo[step];
  const size_t x = anchor_src_pos_, y = anchor_dst_pos_;
  if (R.edgeType == common::EdgeType::UNDIRECTED ||
      S.edgeType == common::EdgeType::UNDIRECTED ||
      (R.srcNodeIdx != x && R.dstNodeIdx != x))
    return;
  const size_t w = R.srcNodeIdx == x ? R.dstNodeIdx : R.srcNodeIdx;
  if (w == x || w == y ||
      !((S.srcNodeIdx == w && S.dstNodeIdx == y) || (S.srcNodeIdx == y && S.dstNodeIdx == w)) ||
      path_edges_[walk].edge_labels.size() != 1 || path_edges_[step].edge_labels.size() != 1)
    return;
  UniqueWalkShape shape;
  shape.walkLabel = path_edges_[walk].edge_labels[0];
  shape.stepLabel = path_edges_[step].edge_labels[0];
  shape.walkOut = (R.srcNodeIdx == x) == (R.edgeType == common::EdgeType::OUTGOING);
  shape.stepOut = (S.srcNodeIdx == w) == (S.edgeType == common::EdgeType::OUTGOING);
  shape.walkTables = path_edges_[walk].physical_label_pairs;
  shape.stepTables = path_edges_[step].physical_label_pairs;
  shape.keyLabels = node_all_labels_[x];
  shape.endLabels = node_all_labels_[w];
  shape.targetLabels = node_all_labels_[y];
  auto key = [&](label_t label) {
    return std::find(shape.keyLabels.begin(), shape.keyLabels.end(), label) != shape.keyLabels.end();
  };
  // Every vertex of a walk must be a key with its own entry.
  if (shape.walkTables.empty() || shape.stepTables.empty() ||
      shape.walkLabel == shape.stepLabel || shape.walkLabel == anchor_edge_label_ ||
      shape.stepLabel == anchor_edge_label_ ||
      std::any_of(shape.walkTables.begin(), shape.walkTables.end(),
                  [&](const auto& t) { return !key(t.first) || !key(t.second); }))
    return;
  unique_walk_ = std::move(shape);
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "UniqueWalkShape target=" << target_name_ << " walk_out=" << unique_walk_->walkOut
              << " step_out=" << unique_walk_->stepOut;
}

bool PatternMaterializedIndex::TryApplyUniqueWalkBatch(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn) {
  if (!unique_walk_ || !txn || changes.empty() || (sign != 1 && sign != -1) ||
      neug::fill::env(neug::fill::Flag::DisableUniqueWalkMaintenance))
    return false;
  const auto& s = *unique_walk_;
  const auto& first = changes.front().identity;
  const std::pair<label_t, label_t> table{first.srcLabel, first.dstLabel};
  auto has = [](const auto& values, const auto& value) {
    return std::find(values.begin(), values.end(), value) != values.end();
  };
  const bool walkEvent = first.edgeLabel == s.walkLabel && has(s.walkTables, table);
  const bool stepEvent = first.edgeLabel == s.stepLabel && has(s.stepTables, table);
  if (walkEvent == stepEvent ||
      std::any_of(changes.begin(), changes.end(), [&](const EdgeChange& change) {
        return change.identity.edgeLabel != first.edgeLabel ||
               change.identity.srcLabel != first.srcLabel ||
               change.identity.dstLabel != first.dstLabel;
      }))
    return false;
  using Node = uint64_t;
  auto node = [](label_t label, vid_t vertex) { return (Node(label) << 32) | vertex; };
  auto labelOf = [](Node n) { return static_cast<label_t>(n >> 32); };
  auto vertexOf = [](Node n) { return static_cast<vid_t>(n & 0xffffffffu); };
  // DELETE runs against the old graph: the batch's edges are still visible
  // there, and the post-state excludes them (by stored endpoints, counting
  // parallel edges). INSERT runs against the new graph.
  phmap::flat_hash_map<uint64_t, int64_t> deleted;
  if (sign < 0)
    for (const auto& change : changes)
      ++deleted[(uint64_t(change.identity.src) << 32) | change.identity.dst];
  struct Hop {
    label_t from, to;
    GenericView view;
    bool event, storedOut;
  };
  std::vector<Hop> parents, children, steps;
  for (const auto& [src, dst] : s.walkTables) {
    const bool event = walkEvent && std::make_pair(src, dst) == table;
    if (s.walkOut) {
      parents.push_back({src, dst, graph.GetGenericOutgoingGraphView(src, dst, s.walkLabel, ts), event, true});
      children.push_back({dst, src, graph.GetGenericIncomingGraphView(dst, src, s.walkLabel, ts), event, false});
    } else {
      parents.push_back({dst, src, graph.GetGenericIncomingGraphView(dst, src, s.walkLabel, ts), event, false});
      children.push_back({src, dst, graph.GetGenericOutgoingGraphView(src, dst, s.walkLabel, ts), event, true});
    }
  }
  for (const auto& [src, dst] : s.stepTables) {
    const bool event = stepEvent && std::make_pair(src, dst) == table;
    if (s.stepOut)
      steps.push_back({src, dst, graph.GetGenericOutgoingGraphView(src, dst, s.stepLabel, ts), event, true});
    else
      steps.push_back({dst, src, graph.GetGenericIncomingGraphView(dst, src, s.stepLabel, ts), event, false});
  }
  std::map<label_t, std::vector<std::pair<label_t, GenericView>>> entries;
  const auto& schema = graph.schema();
  for (auto keyLabel : s.keyLabels)
    for (auto targetLabel : s.targetLabels)
      if (schema.has_edge_label(keyLabel, targetLabel, anchor_edge_label_))
        entries[keyLabel].emplace_back(
            targetLabel, graph.GetGenericOutgoingGraphView(keyLabel, targetLabel, anchor_edge_label_, ts));
  // Post-state neighbours of a vertex over one hop.
  std::vector<vid_t> buffer;
  auto surviving = [&](const Hop& hop, vid_t vertex) {
    buffer.clear();
    for (auto next : hop.view.get_edges(vertex)) buffer.push_back(next);
    if (!hop.event || deleted.empty()) return;
    std::sort(buffer.begin(), buffer.end());
    size_t kept = 0;
    for (size_t i = 0; i < buffer.size();) {
      size_t j = i;
      while (j < buffer.size() && buffer[j] == buffer[i]) ++j;
      const auto pair = hop.storedOut ? (uint64_t(vertex) << 32) | buffer[i]
                                      : (uint64_t(buffer[i]) << 32) | vertex;
      const auto gone = deleted.find(pair);
      if (static_cast<int64_t>(j - i) > (gone == deleted.end() ? 0 : gone->second))
        buffer[kept++] = buffer[i];
      i = j;
    }
    buffer.resize(kept);
  };
  using WalkClock = std::chrono::steady_clock;
  const auto startedAt = WalkClock::now();
  // Affected keys: every vertex with a walk to the update's near endpoint.
  phmap::flat_hash_map<Node, uint32_t> position;
  std::vector<Node> affected;
  auto add = [&](Node n) {
    if (position.try_emplace(n, static_cast<uint32_t>(affected.size())).second)
      affected.push_back(n);
  };
  for (const auto& change : changes) {
    const auto& edge = change.identity;
    const bool sourceSide = walkEvent ? s.walkOut : s.stepOut;
    const auto near = sourceSide ? node(edge.srcLabel, edge.src) : node(edge.dstLabel, edge.dst);
    if (has(s.keyLabels, labelOf(near))) add(near);
  }
  for (size_t i = 0; i < affected.size(); ++i)
    for (const auto& hop : children)
      if (hop.from == labelOf(affected[i]))
        for (auto child : hop.view.get_edges(vertexOf(affected[i])))
          add(node(hop.to, child));
  const auto closedAt = WalkClock::now();
  // New entries: own S ends, plus the entries of every R parent; a parent
  // outside the affected set keeps its stored (still exact) entries.
  const size_t count = affected.size();
  size_t parentEntryReads = 0;
  std::vector<std::vector<Node>> expected(count);
  std::vector<uint32_t> pending(count, 0);
  std::vector<std::vector<uint32_t>> dependents(count);
  for (size_t i = 0; i < count; ++i) {
    const auto label = labelOf(affected[i]);
    const auto vertex = vertexOf(affected[i]);
    if (has(s.endLabels, label))
      for (const auto& hop : steps)
        if (hop.from == label && has(s.targetLabels, hop.to)) {
          surviving(hop, vertex);
          for (auto target : buffer) expected[i].push_back(node(hop.to, target));
        }
    for (const auto& hop : parents) {
      if (hop.from != label) continue;
      surviving(hop, vertex);
      for (auto parent : buffer) {
        const auto parentNode = node(hop.to, parent);
        if (const auto it = position.find(parentNode); it != position.end()) {
          dependents[it->second].push_back(static_cast<uint32_t>(i));
          ++pending[i];
        } else if (const auto stored = entries.find(hop.to); stored != entries.end()) {
          for (const auto& [targetLabel, view] : stored->second) {
            ++parentEntryReads;
            for (auto target : view.get_edges(parent))
              expected[i].push_back(node(targetLabel, target));
          }
        }
      }
    }
  }
  std::vector<uint32_t> ready;
  for (size_t i = 0; i < count; ++i)
    if (!pending[i]) ready.push_back(static_cast<uint32_t>(i));
  size_t done = 0;
  while (!ready.empty()) {
    const auto i = ready.back();
    ready.pop_back();
    ++done;
    auto& own = expected[i];
    std::sort(own.begin(), own.end());
    own.erase(std::unique(own.begin(), own.end()), own.end());
    for (auto dependent : dependents[i]) {
      expected[dependent].insert(expected[dependent].end(), own.begin(), own.end());
      if (!--pending[dependent]) ready.push_back(dependent);
    }
  }
  if (done != count) return false;  // A cyclic walk keeps the general matcher.
  const auto evaluatedAt = WalkClock::now();
  std::map<std::pair<label_t, label_t>, std::vector<std::tuple<vid_t, vid_t>>> removals;
  size_t removed = 0;
  std::map<std::pair<label_t, label_t>, std::vector<std::pair<vid_t, vid_t>>> additions;
  std::vector<Node> kept, seen;
  // These scans see each affected source's whole stored list at this
  // timestamp. Without a repeated target, every removed row's endpoint pair
  // has one visible edge, so the WAL encoder may skip its ordinal walks.
  bool parallelPair = false;
  for (size_t i = 0; i < count; ++i) {
    const auto label = labelOf(affected[i]);
    const auto vertex = vertexOf(affected[i]);
    const auto& want = expected[i];
    kept.clear();
    seen.clear();
    if (const auto stored = entries.find(label); stored != entries.end())
      for (const auto& [targetLabel, view] : stored->second) {
        const auto edges = view.get_edges(vertex);
        for (auto it = edges.begin(); it != edges.end(); ++it) {
          const auto target = node(targetLabel, it.get_vertex());
          if (has(seen, target)) parallelPair = true;
          else seen.push_back(target);
          if (std::binary_search(want.begin(), want.end(), target) && !has(kept, target))
            kept.push_back(target);
          else
            removals[{label, targetLabel}].emplace_back(vertex, it.get_vertex());
        }
      }
    for (auto target : want) {
      if (has(kept, target)) continue;
      if (!schema.has_edge_label(label, labelOf(target), anchor_edge_label_)) return false;
      additions[{label, labelOf(target)}].emplace_back(vertex, vertexOf(target));
    }
  }
  const auto diffedAt = WalkClock::now();
  // One tuple deletes one physical edge between its endpoints.
  for (const auto& [labels, rows] : removals) {
    removed += rows.size();
    auto status = txn->BatchDeleteEdges(labels.first, labels.second, anchor_edge_label_, rows,
                                        /*all_parallel=*/false,
                                        /*unique_endpoint_pairs=*/!parallelPair);
    if (!status.ok())
      THROW_RUNTIME_ERROR("Unique-walk FILL edge deletion failed: " + status.ToString());
  }
  size_t added = 0;
  for (const auto& [labels, rows] : additions) {
    added += rows.size();
    auto status = txn->BatchAddEdges(labels.first, labels.second, anchor_edge_label_, rows);
    if (!status.ok())
      THROW_RUNTIME_ERROR("Unique-walk FILL edge insert failed: " + status.ToString());
  }
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "UniqueWalkBatch target=" << target_name_ << " sign=" << sign
              << " events=" << changes.size() << " affected=" << count
              << " parent_entry_reads=" << parentEntryReads
              << " removed=" << removed << " added=" << added
              << " closure_ns=" << (closedAt - startedAt).count()
              << " evaluate_ns=" << (evaluatedAt - closedAt).count()
              << " diff_ns=" << (diffedAt - evaluatedAt).count()
              << " write_ns=" << (WalkClock::now() - diffedAt).count();
  if (fill_registry_)
    fill_registry_->RecordMaintenancePath(target_name_, "unique_walk", changes.size(), count);
  return true;
}

}  // namespace neug
