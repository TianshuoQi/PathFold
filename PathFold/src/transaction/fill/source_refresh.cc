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
#include "maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;



bool PatternMaterializedIndex::ReuseCleanSourceInitialization(
    const PatternMaterializedIndex& previous) {
  if (!source_runtime_ || !previous.source_runtime_ ||
      !source_catalog_identity_ ||
      source_catalog_identity_ != previous.source_catalog_identity_)
    return false;
  auto& current = *source_runtime_;
  const auto& old = *previous.source_runtime_;
  if (!current.initializationIdentity || !old.initializationIdentity ||
      current.initializationIdentity != old.initializationIdentity ||
      current.initialized || current.dirty || !current.full ||
      !old.initialized || old.dirty || old.full ||
      std::any_of(old.affected.begin(), old.affected.end(),
                  [](const auto& entry) { return !entry.second.empty(); }))
    return false;
  // Do not share the old aux's atomic: schema metadata restoration replaces
  // the catalog objects. Preserve every unsafe carrier, not only the overall
  // verdict, so repairing one key cannot forget other non-unique keys.
  current.unsafeKeys = old.unsafeKeys;
  current.endpointSetState->store(old.endpointSetState->load());
  current.rewriteState->store(old.rewriteState->load());
  current.full = false;
  current.affected.clear();
  current.initialized = true;
  return true;
}
namespace {


template <class Plan>
std::optional<std::vector<std::pair<vid_t, vid_t>>> resolveForestEndpoints(
    const Plan& plan, PropertyGraph& graph, timestamp_t ts,
    label_t source_label, label_t terminal_label,
    label_t materialized_label, const phmap::btree_set<vid_t>& sources,
    size_t* entry_reads = nullptr, size_t* base_reads = nullptr) {
  struct Resolution { uint8_t state = 0; vid_t root = kInvalidVid; uint32_t depth = 0; };
  struct Hop { label_t from, to; GenericView view; };
  using Node = std::pair<label_t, vid_t>;
  std::vector<Hop> hops;
  for (const auto& table : plan.hops) {
    if (plan.outgoing)
      hops.push_back({table.src_label, table.dst_label,
          graph.GetGenericOutgoingGraphView(table.src_label, table.dst_label,
                                             table.edge_label, ts)});
    else
      hops.push_back({table.dst_label, table.src_label,
          graph.GetGenericIncomingGraphView(table.dst_label, table.src_label,
                                             table.edge_label, ts)});
  }
  const bool can_use_entry = plan.lower <= 1 && plan.unbounded &&
      source_label != terminal_label &&
      graph.schema().has_edge_label(source_label, terminal_label,
                                    materialized_label);
  std::optional<GenericView> materialized;
  if (can_use_entry)
    materialized.emplace(graph.GetGenericOutgoingGraphView(
        source_label, terminal_label, materialized_label, ts));
  std::map<label_t, std::vector<Resolution>> memo;
  auto entry = [&](Node node) -> Resolution& {
    auto [it, added] = memo.try_emplace(node.first);
    if (added) it->second.resize(graph.LidNum(node.first));
    return it->second.at(node.second);
  };
  std::vector<Node> path;
  std::vector<std::pair<vid_t, vid_t>> result;
  result.reserve(sources.size());
  for (auto source : sources) {
    if (!graph.IsValidLid(source_label, source, ts)) continue;
    Node current{source_label, source};
    Resolution resolved;
    path.clear();
    while (true) {
      if (current.first == terminal_label) {
        resolved = {2, current.second, 0};
        break;
      }
      auto& cached = entry(current);
      if (cached.state == 2) { resolved = cached; break; }
      if (cached.state == 1) return std::nullopt;  // Cycle: use exact query.
      // An unaffected parent's materialized row is already its exact root.
      // Affected parents must be resolved from the post-update base graph,
      // because their stored rows may still reflect the previous batch.
      if (materialized && current.first == source_label && !path.empty() &&
          !sources.contains(current.second)) {
        if (entry_reads) ++*entry_reads;
        auto edges = materialized->get_edges(current.second);
        auto it = edges.begin();
        if (it != edges.end()) {
          const auto root = it.get_vertex();
          if (++it != edges.end()) return std::nullopt;
          resolved = {2, root, 0};
          break;
        }
      }
      cached.state = 1;
      path.push_back(current);
      std::optional<Node> parent;
      for (const auto& hop : hops) {
        if (hop.from != current.first) continue;
        if (base_reads) ++*base_reads;
        for (auto next : hop.view.get_edges(current.second)) {
          if (parent) return std::nullopt;  // Also preserves parallel-edge bags.
          parent = Node{hop.to, next};
        }
      }
      if (!parent) { resolved = {2, kInvalidVid, 0}; break; }
      current = *parent;
    }
    for (auto it = path.rbegin(); it != path.rend(); ++it) {
      if (resolved.root != kInvalidVid) ++resolved.depth;
      entry(*it) = resolved;
    }
    if (resolved.root != kInvalidVid && resolved.depth >= plan.lower &&
        (plan.unbounded || resolved.depth < plan.upper))
      result.emplace_back(source, resolved.root);
  }
  return result;
}
}  // namespace


void PatternMaterializedIndex::MarkSourceAffected(PropertyGraph& graph,
                                                  timestamp_t ts, label_t label,
                                                  vid_t vertex) {
  auto& r = *source_runtime_;
  // Vertex property changes can alter the forum window or a matching row.
  // Discard the zero-result proof until a full source rebuild reestablishes it.
  if (r.sparseDateWindow) r.sparseDateWindow->noInteraction = false;
  if (r.generalNodeExtremum &&
      (!r.generalNodeExtremum->pending.empty() ||
       !r.generalNodeExtremum->extraPending.empty())) {
    for (const auto& [key, unused] : r.generalNodeExtremum->pending)
      r.affected[r.target].insert(key);
    for (const auto& [key, unused] : r.generalNodeExtremum->extraPending)
      r.affected[r.target].insert(key);
    r.generalNodeExtremum->pending.clear();
    r.generalNodeExtremum->extraPending.clear();
  }
  if (r.generalRelExtremum &&
      (!r.generalRelExtremum->pending.empty() ||
       !r.generalRelExtremum->extraPending.empty())) {
    auto& plan = *r.generalRelExtremum;
    for (const auto& [key, unused] : plan.pending)
      r.affected[plan.source].insert(static_cast<vid_t>(key >> 32));
    for (const auto& [key, unused] : plan.extraPending)
      r.affected[plan.source].insert(static_cast<vid_t>(key >> 32));
    plan.pending.clear();
    plan.extraPending.clear();
  }
  if (r.directNodeExtremum && !r.directNodeExtremum->pending.empty()) {
    for (const auto& [key, unused] : r.directNodeExtremum->pending)
      r.affected[r.target].insert(key);
    r.directNodeExtremum->pending.clear();
  }
  if (r.studyPairCountMin && !r.studyPairCountMin->pendingPairs.empty()) {
    for (auto pair : r.studyPairCountMin->pendingPairs)
      r.affected[r.studyPairCountMin->person].insert(static_cast<vid_t>(pair >> 32));
    r.studyPairCountMin->clearPending();
  }
  if (r.endpointPairJoin && !r.endpointPairJoin->pendingPairs.empty()) {
    for (auto pair : r.endpointPairJoin->pendingPairs)
      r.affected[r.endpointPairJoin->source].insert(static_cast<vid_t>(pair >> 32));
    r.endpointPairJoin->pendingPairs.clear();
  }
  if (r.mirrorPending) {
    if (const auto producer = mirror_producer_.lock(); producer &&
        producer->source_runtime_) {
      auto& source = *producer->source_runtime_;
      source.mirrorBatch = nullptr;
      source.mirrorPublished = false;
      source.mirrorValueUpdates.clear();
      source.mirrorPresenceUpdates.clear();
    }
    r.mirrorPending = false;
  }
  r.filteredDeltaReady = false;
  r.filteredDeltas.clear();
  r.filteredTagMatches.clear();
  r.filteredDateMatches.clear();
  r.filteredCreatorCache.clear();
  r.countDeltaReady = false;
  r.countDeltas.clear();
  r.secondaryCountDeltas.clear();
  r.carrierPairsReady = false;
  r.carrierPairsOnly = false;
  r.changedCarrierSlots.clear();
  r.pathCountsReady = false;
  r.forestProofReady = false;
  using Node = std::pair<label_t, vid_t>;
  const bool endpoint =
      std::any_of(r.nodeLabels.begin(), r.nodeLabels.end(),
                  [&](const auto& labels) { return labels.count(label); });
  bool interior = false;
  for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i)
    if (pattern_ir_.relsInfo[i].relType != common::QueryRelType::NON_RECURSIVE)
      for (const auto& table : r.hopTables[i])
        interior |= table.src_label == label || table.dst_label == label;
  if (!endpoint && !interior)
    return;
  if (r.replyTreeCount) {
    auto& tree = *r.replyTreeCount;
    const bool hadPendingEdges = !tree.pending.empty();
    if (hadPendingEdges)
      tree.rememberAffected(graph, ts, tree.pending, r.affected[tree.person]);
    tree.ready = false;
    tree.pending.clear();
  }
  r.dirty = true;
  if (!r.initialized || r.full)
    return;
  std::vector<std::set<Node>> seeds(r.nodeLabels.size());
  for (size_t i = 0; i < seeds.size(); ++i)
    if (r.nodeLabels[i].count(label))
      seeds[i].emplace(label, vertex);
  // A changed node can lie inside a recursive relationship, rather than at
  // either named pattern endpoint. Reach both endpoint domains first, then
  // follow the ordinary carrier-dependency tree. In particular, deleting a
  // middle REPLYOF edge invalidates every descendant's ROOT_POST row.
  for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
    const auto& rel = pattern_ir_.relsInfo[i];
    if (rel.relType == common::QueryRelType::NON_RECURSIVE)
      continue;
    if (std::none_of(r.hopTables[i].begin(), r.hopTables[i].end(),
                     [&](const auto& t) {
                       return t.src_label == label || t.dst_label == label;
                     }))
      continue;
    for (auto target : {rel.srcNodeIdx, rel.dstNodeIdx}) {
      const bool forward = target == rel.dstNodeIdx;
      const bool out =
          rel.edgeType == common::EdgeType::UNDIRECTED ||
          (forward == (rel.edgeType == common::EdgeType::OUTGOING));
      const bool in = rel.edgeType == common::EdgeType::UNDIRECTED || !out;
      std::set<Node> seen{{label, vertex}};
      std::vector<Node> queue{{label, vertex}};
      for (size_t at = 0; at < queue.size(); ++at) {
        const auto [current_label, current_vertex] = queue[at];
        if (r.nodeLabels[target].count(current_label))
          seeds[target].emplace(current_label, current_vertex);
        auto collect = [&](auto edges, label_t next_label) {
          for (auto next : edges)
            if (seen.emplace(next_label, next).second)
              queue.emplace_back(next_label, next);
        };
        for (const auto& table : r.hopTables[i]) {
          if (out && current_label == table.src_label)
            collect(
                graph
                    .GetGenericOutgoingGraphView(current_label, table.dst_label,
                                                 table.edge_label, ts)
                    .get_edges(current_vertex),
                table.dst_label);
          if (in && current_label == table.dst_label)
            collect(
                graph
                    .GetGenericIncomingGraphView(current_label, table.src_label,
                                                 table.edge_label, ts)
                    .get_edges(current_vertex),
                table.src_label);
        }
      }
    }
  }
  for (size_t start = 0; start < r.nodeLabels.size(); ++start) {
    if (seeds[start].empty())
      continue;
    if (start != r.anchor && r.parentRel[start] < 0) {
      THROW_RUNTIME_ERROR(
          "FILL source carrier became disconnected after registration");
    }
    std::set<Node> current = std::move(seeds[start]);
    size_t position = start;
    while (position != r.anchor && !current.empty()) {
      auto relIndex = r.parentRel.at(position);
      if (relIndex < 0)
        THROW_RUNTIME_ERROR("Source carrier dependency is disconnected");
      const auto& rel = pattern_ir_.relsInfo[relIndex];
      auto other = rel.srcNodeIdx == position ? rel.dstNodeIdx : rel.srcNodeIdx;
      bool forward = rel.srcNodeIdx == position;
      bool out = rel.edgeType == common::EdgeType::UNDIRECTED ||
                 (forward == (rel.edgeType == common::EdgeType::OUTGOING));
      bool in = rel.edgeType == common::EdgeType::UNDIRECTED || !out;
      const bool recursive = rel.relType != common::QueryRelType::NON_RECURSIVE;
      std::set<Node> reached;
      std::vector<Node> queue(current.begin(), current.end());
      if (recursive)
        reached = current;
      const auto initial = queue.size();
      for (size_t at = 0; at < queue.size(); ++at) {
        auto [l, v] = queue[at];
        auto collect = [&](auto edges, label_t nextLabel) {
          for (auto neighbor : edges)
            if (reached.emplace(nextLabel, neighbor).second && recursive)
              queue.emplace_back(nextLabel, neighbor);
        };
        for (const auto& table : r.hopTables[relIndex]) {
          if (out && l == table.src_label)
            collect(graph
                        .GetGenericOutgoingGraphView(l, table.dst_label,
                                                     table.edge_label, ts)
                        .get_edges(v),
                    table.dst_label);
          if (in && l == table.dst_label)
            collect(graph
                        .GetGenericIncomingGraphView(l, table.src_label,
                                                     table.edge_label, ts)
                        .get_edges(v),
                    table.src_label);
        }
        if (!recursive && at + 1 == initial)
          break;
      }
      current.clear();
      for (const auto& node : reached)
        if (r.nodeLabels[other].count(node.first))
          current.insert(node);
      position = other;
    }
    for (const auto& [l, v] : current)
      r.affected[l].insert(v);
  }
}

void PatternMaterializedIndex::MarkSourceEdgesAffected(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes) {
  if (changes.empty())
    return;
  auto& r = *source_runtime_;
  r.mirrorBatch = nullptr;
  r.mirrorPublished = false;
  r.mirrorValueUpdates.clear();
  r.mirrorPresenceUpdates.clear();
  if (r.generalNodeExtremum && r.initialized && !r.full &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [&](const auto& entry) {
                    return entry.first == r.target || entry.second.empty();
                  }) &&
      !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
    auto& plan = *r.generalNodeExtremum;
    auto& matcher = *plan.matcher;
    const auto stored = graph.GetVertexPropertyColumn(r.target, plan.targetProperty);
    const auto presence = graph.GetVertexPropertyColumn(r.target, plan.presenceProperty);
    auto& affected = r.affected[r.target];
    std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
    matcher.BindAstColumns(graph, ts, boundAsts);
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      for (size_t pi = 0; pi < matcher.traversal_plans_.size(); ++pi) {
        if (matcher.traversal_plans_[pi].edgeLabel != edge.edgeLabel)
          continue;
        auto derivations = matcher.CompleteAnchoredMatch(
            graph, ts, pi, edge.src, edge.dst, edge.srcLabel,
            edge.dstLabel, &edge);
        for (const auto& derivation : derivations) {
          const auto key = derivation.nodeVids[matcher.anchor_pos_];
          if (key == kInvalidVid || affected.contains(key)) continue;
          const auto rows = presence->get_prop(key);
          for (const auto& extra : plan.extraColumns) {
            const auto& extraColumn = matcher.aggregate_columns_[extra.aggregateColumn];
            const auto candidate = matcher.ComputeContributionWithAst(
                graph, ts, extraColumn, derivation, &boundAsts,
                extra.aggregateColumn);
            if (candidate.type() == DataTypeId::kEmpty) {
              if (rows.type() != DataTypeId::kInt64 || rows.as_int64() == 0)
                affected.insert(key);
              continue;
            }
            const auto storedExtra = graph.GetVertexPropertyColumn(
                r.target, extra.targetProperty);
            auto current = storedExtra->get_prop(key);
            bool hasPending = false;
            if (const auto pendingKey = plan.extraPending.find(key);
                pendingKey != plan.extraPending.end())
              if (const auto found = pendingKey->second.find(extra.aggregateColumn);
                  found != pendingKey->second.end()) {
                current = found->second;
                hasPending = true;
              }
            const bool unordered = candidate.type() == extra.valueType &&
                current.type() == extra.valueType &&
                ((extra.valueType == DataTypeId::kFloat &&
                  (std::isnan(candidate.as_float()) || std::isnan(current.as_float()))) ||
                 (extra.valueType == DataTypeId::kDouble &&
                  (std::isnan(candidate.as_double()) || std::isnan(current.as_double()))));
            if (candidate.type() != extra.valueType ||
                current.type() != extra.valueType ||
                rows.type() != DataTypeId::kInt64 || unordered) {
              affected.insert(key);
              break;
            }
            if (change.kind == EdgeChangeKind::DELETE) {
              if (candidate == current) {
                affected.insert(key);
                break;
              }
            } else if ((rows.as_int64() == 0 && !hasPending) ||
                       (extra.minimum ? candidate < current : current < candidate)) {
              plan.extraPending[key][extra.aggregateColumn] = candidate;
            }
          }
          if (affected.contains(key)) continue;
          const auto& column = matcher.aggregate_columns_[plan.aggregateColumn];
          const auto candidate = matcher.ComputeContributionWithAst(
              graph, ts, column, derivation, &boundAsts, plan.aggregateColumn);
          const auto found = plan.pending.find(key);
          const auto current = found == plan.pending.end()
              ? stored->get_prop(key) : found->second;
          const bool unordered = candidate.type() == plan.valueType &&
              current.type() == plan.valueType &&
              ((plan.valueType == DataTypeId::kFloat &&
                (std::isnan(candidate.as_float()) || std::isnan(current.as_float()))) ||
               (plan.valueType == DataTypeId::kDouble &&
                (std::isnan(candidate.as_double()) || std::isnan(current.as_double()))));
          if (candidate.type() == DataTypeId::kEmpty) {
            if (rows.type() != DataTypeId::kInt64 || rows.as_int64() == 0)
              affected.insert(key);
            continue;
          }
          if (candidate.type() != plan.valueType ||
              current.type() != plan.valueType ||
              rows.type() != DataTypeId::kInt64 || unordered) {
            affected.insert(key);
            continue;
          }
          if (change.kind == EdgeChangeKind::DELETE) {
            if (candidate == current) affected.insert(key);
          } else {
            const bool noRows = rows.as_int64() == 0 && found == plan.pending.end();
            if (noRows ||
                (plan.minimum ? candidate < current : current < candidate)) {
              plan.pending[key] = candidate;
            }
          }
        }
      }
    }
    for (auto key : affected) plan.pending.erase(key);
    for (auto key : affected) plan.extraPending.erase(key);
    r.dirty |= !affected.empty() || !plan.pending.empty() ||
        !plan.extraPending.empty();
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "generic_extremum", changes.size(), affected.size());
    return;
  }
  if (r.generalNodeExtremum &&
      (!r.generalNodeExtremum->pending.empty() ||
       !r.generalNodeExtremum->extraPending.empty())) {
    for (const auto& [key, unused] : r.generalNodeExtremum->pending)
      r.affected[r.target].insert(key);
    for (const auto& [key, unused] : r.generalNodeExtremum->extraPending)
      r.affected[r.target].insert(key);
    r.generalNodeExtremum->pending.clear();
    r.generalNodeExtremum->extraPending.clear();
  }
  if (r.generalRelExtremum && r.initialized && !r.full &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [&](const auto& entry) {
                    return entry.first == r.generalRelExtremum->source ||
                           entry.second.empty();
                  }) &&
      !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
    auto& plan = *r.generalRelExtremum;
    auto& matcher = *plan.matcher;
    const auto outgoing = graph.GetGenericOutgoingGraphView(
        plan.source, plan.destination, r.target, ts);
    const auto stored = graph.GetEdgeDataAccessor(
        plan.source, plan.destination, r.target, plan.targetProperty);
    const auto presence = graph.GetEdgeDataAccessor(
        plan.source, plan.destination, r.target, plan.presenceProperty);
    auto& affected = r.affected[plan.source];
    std::vector<std::unique_ptr<execution::BindedExprBase>> boundAsts;
    matcher.BindAstColumns(graph, ts, boundAsts);
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      for (size_t pi = 0; pi < matcher.traversal_plans_.size(); ++pi) {
        if (matcher.traversal_plans_[pi].edgeLabel != edge.edgeLabel)
          continue;
        auto derivations = matcher.CompleteAnchoredMatch(
            graph, ts, pi, edge.src, edge.dst, edge.srcLabel,
            edge.dstLabel, &edge);
        for (const auto& derivation : derivations) {
          const auto source = derivation.nodeVids[matcher.anchor_src_pos_];
          const auto destination = derivation.nodeVids[matcher.anchor_dst_pos_];
          if (source == kInvalidVid || destination == kInvalidVid ||
              affected.contains(source)) continue;
          const uint64_t key = (uint64_t(source) << 32) | destination;
          Property current, rows;
          size_t matches = 0;
          const auto adjacent = outgoing.get_edges(source);
          for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
            if (it.get_vertex() != destination) continue;
            current = stored.get_data(it);
            rows = presence.get_data(it);
            ++matches;
          }
          for (const auto& extra : plan.extraColumns) {
            const auto& extraColumn = matcher.aggregate_columns_[extra.aggregateColumn];
            const auto candidate = matcher.ComputeContributionWithAst(
                graph, ts, extraColumn, derivation, &boundAsts,
                extra.aggregateColumn);
            if (candidate.type() == DataTypeId::kEmpty) {
              if (rows.type() != DataTypeId::kInt64 || rows.as_int64() == 0)
                affected.insert(source);
              continue;
            }
            const auto extraStored = graph.GetEdgeDataAccessor(
                plan.source, plan.destination, r.target, extra.targetProperty);
            Property extraCurrent;
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
              if (it.get_vertex() == destination)
                extraCurrent = extraStored.get_data(it);
            auto pendingKey = plan.extraPending.find(key);
            bool hasPending = false;
            if (pendingKey != plan.extraPending.end()) {
              auto found = pendingKey->second.find(extra.aggregateColumn);
              if (found != pendingKey->second.end()) {
                extraCurrent = found->second;
                hasPending = true;
              }
            }
            const bool unordered = candidate.type() == extra.valueType &&
                extraCurrent.type() == extra.valueType &&
                ((extra.valueType == DataTypeId::kFloat &&
                  (std::isnan(candidate.as_float()) || std::isnan(extraCurrent.as_float()))) ||
                 (extra.valueType == DataTypeId::kDouble &&
                  (std::isnan(candidate.as_double()) || std::isnan(extraCurrent.as_double()))));
            if (matches != 1 || candidate.type() != extra.valueType ||
                extraCurrent.type() != extra.valueType ||
                rows.type() != DataTypeId::kInt64 || unordered) {
              affected.insert(source);
              break;
            }
            if (change.kind == EdgeChangeKind::DELETE) {
              if (candidate == extraCurrent) {
                affected.insert(source);
                break;
              }
            } else if ((rows.as_int64() == 0 && !hasPending) ||
                       (extra.minimum ? candidate < extraCurrent
                                      : extraCurrent < candidate)) {
              plan.extraPending[key][extra.aggregateColumn] = candidate;
            }
          }
          if (affected.contains(source)) continue;
          const auto& column = matcher.aggregate_columns_[plan.aggregateColumn];
          const auto candidate = matcher.ComputeContributionWithAst(
              graph, ts, column, derivation, &boundAsts, plan.aggregateColumn);
          const auto found = plan.pending.find(key);
          if (found != plan.pending.end()) current = found->second;
          const bool unordered = candidate.type() == plan.valueType &&
              current.type() == plan.valueType &&
              ((plan.valueType == DataTypeId::kFloat &&
                (std::isnan(candidate.as_float()) || std::isnan(current.as_float()))) ||
               (plan.valueType == DataTypeId::kDouble &&
                (std::isnan(candidate.as_double()) || std::isnan(current.as_double()))));
          if (candidate.type() == DataTypeId::kEmpty) {
            if (rows.type() != DataTypeId::kInt64 || rows.as_int64() == 0)
              affected.insert(source);
            continue;
          }
          if (matches != 1 || candidate.type() != plan.valueType ||
              current.type() != plan.valueType ||
              rows.type() != DataTypeId::kInt64 || unordered) {
            affected.insert(source);
            continue;
          }
          if (change.kind == EdgeChangeKind::DELETE) {
            if (candidate == current) affected.insert(source);
          } else {
            const bool noRows = rows.as_int64() == 0 && found == plan.pending.end();
            if (noRows ||
                (plan.minimum ? candidate < current : current < candidate))
              plan.pending[key] = candidate;
          }
        }
      }
    }
    for (auto it = plan.pending.begin(); it != plan.pending.end(); ) {
      if (affected.contains(static_cast<vid_t>(it->first >> 32)))
        it = plan.pending.erase(it);
      else ++it;
    }
    for (auto it = plan.extraPending.begin(); it != plan.extraPending.end(); ) {
      if (affected.contains(static_cast<vid_t>(it->first >> 32)))
        it = plan.extraPending.erase(it);
      else ++it;
    }
    r.dirty |= !affected.empty() || !plan.pending.empty() ||
        !plan.extraPending.empty();
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "generic_extremum", changes.size(), affected.size());
    return;
  }
  if (r.generalRelExtremum &&
      (!r.generalRelExtremum->pending.empty() ||
       !r.generalRelExtremum->extraPending.empty())) {
    auto& plan = *r.generalRelExtremum;
    for (const auto& [key, unused] : plan.pending)
      r.affected[plan.source].insert(static_cast<vid_t>(key >> 32));
    for (const auto& [key, unused] : plan.extraPending)
      r.affected[plan.source].insert(static_cast<vid_t>(key >> 32));
    plan.pending.clear();
    plan.extraPending.clear();
  }
  if (r.directNodeExtremum && r.initialized && !r.full &&
      (!r.dirty || !r.directNodeExtremum->pending.empty()) &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); }) &&
      !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH")) {
    auto& plan = *r.directNodeExtremum;
    const bool matching = std::all_of(changes.begin(), changes.end(),
        [&](const auto& change) {
          const auto& edge = change.identity;
          return change.kind == changes.front().kind &&
              ((edge.edgeLabel == plan.edge && edge.srcLabel == plan.source &&
                edge.dstLabel == plan.destination) ||
               (plan.secondHop && edge.edgeLabel == plan.secondHop->edge &&
                edge.srcLabel == plan.secondHop->source &&
                edge.dstLabel == plan.secondHop->destination));
        });
    if (matching) {
      std::shared_ptr<ColumnBase> values;
      std::optional<GenericView> valueEdges;
      std::optional<EdgeDataAccessor> edgeValues;
      if (plan.valueOnEdge) {
        const auto& valueHop = plan.secondHop
            ? *plan.secondHop
            : SourceRuntime::DirectNodeExtremum::Hop{
                  plan.edge, plan.source, plan.destination};
        valueEdges.emplace(graph.GetGenericOutgoingGraphView(
            valueHop.source, valueHop.destination, valueHop.edge, ts));
        const auto name = graph.schema()
            .get_edge_schema(valueHop.source, valueHop.destination, valueHop.edge)
            ->get_property_name(plan.valueProperty);
        edgeValues.emplace(graph.GetEdgeDataAccessor(
            valueHop.source, valueHop.destination, valueHop.edge, name));
      } else {
        values = graph.GetVertexPropertyColumn(
            plan.valueLabel, plan.valueProperty);
      }
      const auto stored = graph.GetVertexPropertyColumn(
          r.target, plan.targetProperty);
      const auto presence = graph.GetVertexPropertyColumn(
          r.target, plan.presenceProperty);
      auto& affected = r.affected[r.target];
      auto consider = [&](vid_t key, const Property& candidate,
                          EdgeChangeKind kind) {
        if (affected.contains(key)) return;
        const auto present = presence->get_prop(key);
        const auto found = plan.pending.find(key);
        const auto current = found == plan.pending.end()
            ? stored->get_prop(key) : found->second;
        const bool unordered = candidate.type() == plan.valueType &&
            current.type() == plan.valueType &&
            ((plan.valueType == DataTypeId::kFloat &&
              (std::isnan(candidate.as_float()) || std::isnan(current.as_float()))) ||
             (plan.valueType == DataTypeId::kDouble &&
              (std::isnan(candidate.as_double()) || std::isnan(current.as_double()))));
        if (candidate.type() != plan.valueType ||
            present.type() != DataTypeId::kInt64 ||
            current.type() != plan.valueType || unordered) {
          affected.insert(key);
          return;
        }
        const auto zero = get_default_value(plan.valueType);
        if (kind == EdgeChangeKind::DELETE) {
          if (candidate == current)
            affected.insert(key);
        } else if ((present.as_int64() == 0 && found == plan.pending.end()) ||
                   (current == zero && found == plan.pending.end()) ||
                   (plan.minimum ? candidate < current : current < candidate)) {
          // A stored zero can also represent a group of all-NULL inputs.
          // Re-evaluate that ambiguous key instead of guessing its extremum.
          if (present.as_int64() != 0 && current == zero &&
              found == plan.pending.end())
            affected.insert(key);
          else
            plan.pending[key] = candidate;
        }
      };
      for (const auto& change : changes) {
        const auto& edge = change.identity;
        if (!plan.secondHop) {
          const auto key = plan.anchorIsSource ? edge.src : edge.dst;
          if (plan.valueOnEdge) {
            bool located = false;
            const auto adjacent = valueEdges->get_edges(edge.src);
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
              if (it.get_vertex() != edge.dst ||
                  it.get_offset() != edge.oeOffset) continue;
              consider(key, edgeValues->get_data(it), change.kind);
              located = true;
              break;
            }
            if (!located) affected.insert(key);
          } else {
            consider(key, values->get_prop(
                plan.anchorIsSource ? edge.dst : edge.src), change.kind);
          }
        } else if (edge.edgeLabel == plan.edge &&
                   edge.srcLabel == plan.source &&
                   edge.dstLabel == plan.destination) {
          const auto next = graph.GetGenericOutgoingGraphView(
              plan.secondHop->source, plan.secondHop->destination,
              plan.secondHop->edge, ts);
          if (plan.valueOnEdge) {
            const auto adjacent = next.get_edges(edge.dst);
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
              consider(edge.src, edgeValues->get_data(it), change.kind);
          } else {
            for (auto valueNode : next.get_edges(edge.dst))
              consider(edge.src, values->get_prop(valueNode), change.kind);
          }
        } else {
          const auto prior = graph.GetGenericIncomingGraphView(
              plan.destination, plan.source, plan.edge, ts);
          if (plan.valueOnEdge) {
            bool located = false;
            const auto adjacent = valueEdges->get_edges(edge.src);
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
              if (it.get_vertex() != edge.dst ||
                  it.get_offset() != edge.oeOffset) continue;
              for (auto key : prior.get_edges(edge.src))
                consider(key, edgeValues->get_data(it), change.kind);
              located = true;
              break;
            }
            if (!located)
              for (auto key : prior.get_edges(edge.src)) affected.insert(key);
          } else {
            for (auto key : prior.get_edges(edge.src))
              consider(key, values->get_prop(edge.dst), change.kind);
          }
        }
      }
      if (!affected.empty()) {
        for (const auto& [key, unused] : plan.pending) affected.insert(key);
        plan.pending.clear();
        r.dirty = true;
      } else if (!plan.pending.empty()) {
        r.dirty = true;
      }
      if (fill_registry_) fill_registry_->RecordMaintenancePath(
          target_name_, "direct_extremum", changes.size(), affected.size());
      return;
    }
  }
  if (r.directNodeExtremum && !r.directNodeExtremum->pending.empty()) {
    for (const auto& [key, unused] : r.directNodeExtremum->pending)
      r.affected[r.target].insert(key);
    r.directNodeExtremum->pending.clear();
  }
  if (r.studyPairCountMin && r.initialized && !r.full &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); }) &&
      !neug::fill::env(neug::fill::Flag::DisableStudyPairCountMin) &&
      !neug::fill::env(neug::fill::TestHook::FailSourceRefresh)) {
    auto& proof = *r.studyPairCountMin;
    const auto& first = changes.front().identity;
    const bool knows = first.edgeLabel == proof.knows &&
        first.srcLabel == proof.person && first.dstLabel == proof.person;
    const bool study = first.edgeLabel == proof.study &&
        first.srcLabel == proof.person && first.dstLabel == proof.university;
    const bool homogeneous = std::all_of(changes.begin(), changes.end(),
        [&](const auto& change) {
          const auto& edge = change.identity;
          return change.kind == changes.front().kind &&
              std::tie(edge.edgeLabel, edge.srcLabel, edge.dstLabel) ==
                  std::tie(first.edgeLabel, first.srcLabel, first.dstLabel);
        });
    if ((knows || study) && homogeneous &&
        (!r.dirty || !r.studyPairCountMin->pendingPairs.empty())) {
      auto& pending = r.studyPairCountMin->pendingPairs;
      auto pack = [](vid_t source, vid_t destination) {
        return (uint64_t(source) << 32) | uint64_t(destination);
      };
      if (knows) {
        for (const auto& change : changes) {
          const auto key = pack(change.identity.src, change.identity.dst);
          pending.insert(key);
          proof.dirtyMinPairs.insert(key);
        }
      } else {
        const auto out = graph.GetGenericOutgoingGraphView(
            proof.person, proof.person, proof.knows, ts);
        const auto in = graph.GetGenericIncomingGraphView(
            proof.person, proof.person, proof.knows, ts);
        const auto students = graph.GetGenericIncomingGraphView(
            proof.university, proof.person, proof.study, ts);
        const auto studyEdges = graph.GetGenericOutgoingGraphView(
            proof.person, proof.university, proof.study, ts);
        const auto yearName = graph.schema()
            .get_edge_schema(proof.person, proof.university, proof.study)
            ->get_property_name(proof.yearProperty);
        const auto years = graph.GetEdgeDataAccessor(
            proof.person, proof.university, proof.study, yearName);
        const auto minName = graph.schema()
            .get_edge_schema(proof.person, proof.person, proof.knows)
            ->get_property_name(proof.minProperty);
        const auto storedMin = graph.GetEdgeDataAccessor(
            proof.person, proof.person, proof.knows, minName);
        phmap::flat_hash_map<vid_t, phmap::flat_hash_set<vid_t>> byUniversity;
        for (const auto& change : changes) {
          if (change.kind == EdgeChangeKind::DELETE &&
              !proof.insertedMinCandidates.empty())
            proof.dirtyMinPairs.insert(pending.begin(), pending.end());
          const auto person = change.identity.src;
          const auto university = change.identity.dst;
          std::optional<double> changedYear;
          const auto changedEdges = studyEdges.get_edges(person);
          for (auto edge = changedEdges.begin(); edge != changedEdges.end(); ++edge) {
            if (edge.get_vertex() != university ||
                edge.get_offset() != change.identity.oeOffset) continue;
            const auto value = years.get_data(edge);
            if (value.type() == DataTypeId::kInt32)
              changedYear = double(value.as_int32());
            else if (value.type() == DataTypeId::kInt64)
              changedYear = double(value.as_int64());
            break;
          }
          auto [entry, inserted] = byUniversity.try_emplace(university);
          if (inserted)
            for (auto other : students.get_edges(university))
              entry->second.insert(other);
          const auto& peers = entry->second;
          bool touched = false;
          auto record = [&](vid_t source, vid_t destination) {
            touched = true;
            const auto key = pack(source, destination);
            pending.insert(key);
            if (source == destination || !changedYear) {
              proof.dirtyMinPairs.insert(key);
              return;
            }
            const auto other = source == person ? destination : source;
            const auto peerEdges = studyEdges.get_edges(other);
            for (auto peer = peerEdges.begin(); peer != peerEdges.end(); ++peer) {
              if (peer.get_vertex() != university) continue;
              const auto value = years.get_data(peer);
              if (value.type() != DataTypeId::kInt32 &&
                  value.type() != DataTypeId::kInt64) {
                proof.dirtyMinPairs.insert(key);
                return;
              }
              const double peerYear = value.type() == DataTypeId::kInt32
                  ? double(value.as_int32()) : double(value.as_int64());
              const double gap = std::abs(*changedYear - peerYear);
              if (change.kind == EdgeChangeKind::INSERT) {
                auto [candidate, added] =
                    proof.insertedMinCandidates.try_emplace(key, gap);
                if (!added) candidate->second = std::min(candidate->second, gap);
              } else {
                bool found = false;
                const auto sourceEdges = out.get_edges(source);
                for (auto edge = sourceEdges.begin(); edge != sourceEdges.end(); ++edge) {
                  if (edge.get_vertex() != destination) continue;
                  found = true;
                  const auto current = storedMin.get_data(edge);
                  if (current.type() != DataTypeId::kDouble ||
                      current.as_double() == gap)
                    proof.dirtyMinPairs.insert(key);
                }
                if (!found) proof.dirtyMinPairs.insert(key);
              }
            }
          };
          for (auto neighbor : out.get_edges(person))
            if (peers.contains(neighbor)) record(person, neighbor);
          for (auto neighbor : in.get_edges(person))
            if (peers.contains(neighbor)) record(neighbor, person);
          if (touched && change.kind == EdgeChangeKind::INSERT)
            proof.changedStudyEdges.emplace(
                person, university, change.identity.oeOffset);
        }
      }
      if (!pending.empty()) r.dirty = true;
      return;
    }
  }
  if (r.endpointPairJoin && r.initialized && !r.full &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); }) &&
      (!r.dirty || !r.endpointPairJoin->pendingPairs.empty()) &&
      !neug::fill::env(neug::fill::TestHook::FailSourceRefresh)) {
    auto& join = *r.endpointPairJoin;
    const auto& first = changes.front().identity;
    const bool homogeneous = std::all_of(changes.begin(), changes.end(),
        [&](const auto& change) {
          const auto& edge = change.identity;
          return change.kind == changes.front().kind &&
              std::tie(edge.edgeLabel, edge.srcLabel, edge.dstLabel) ==
                  std::tie(first.edgeLabel, first.srcLabel, first.dstLabel);
        });
    if (homogeneous) {
      auto& pending = join.pendingPairs;
      auto pack = [](vid_t source, vid_t destination) {
        return (uint64_t(source) << 32) | uint64_t(destination);
      };
      auto is = [&](label_t edge, label_t source, label_t destination) {
        return first.edgeLabel == edge && first.srcLabel == source && first.dstLabel == destination;
      };
      if (is(join.edge, join.source, join.destination)) {
        for (const auto& change : changes)
          pending.insert(pack(change.identity.src, change.identity.dst));
      } else {
        // A chain edge changes the side value of the keys it walks back to;
        // every joining edge at those keys is re-decided.
        for (size_t side = 0; side < 2; ++side) {
          const auto& chain = join.chains[side];
          for (size_t hop = 0; hop < chain.size(); ++hop) {
            if (!is(chain[hop].edge, chain[hop].source, chain[hop].destination)) continue;
            phmap::flat_hash_set<vid_t> current;
            for (const auto& change : changes)
              current.insert(chain[hop].forward ? change.identity.src : change.identity.dst);
            for (size_t back = hop; back-- > 0;) {
              const auto& step = chain[back];
              const auto view = step.forward
                  ? graph.GetGenericIncomingGraphView(step.destination, step.source, step.edge, ts)
                  : graph.GetGenericOutgoingGraphView(step.source, step.destination, step.edge, ts);
              phmap::flat_hash_set<vid_t> previous;
              for (auto vertex : current)
                for (auto neighbor : view.get_edges(vertex)) previous.insert(neighbor);
              current.swap(previous);
            }
            if (side == 0) {
              const auto out = graph.GetGenericOutgoingGraphView(
                  join.source, join.destination, join.edge, ts);
              for (auto key : current)
                for (auto neighbor : out.get_edges(key)) pending.insert(pack(key, neighbor));
            } else {
              const auto in = graph.GetGenericIncomingGraphView(
                  join.destination, join.source, join.edge, ts);
              for (auto key : current)
                for (auto neighbor : in.get_edges(key)) pending.insert(pack(neighbor, key));
            }
          }
        }
        // A table outside the proven pattern changes no row.
      }
      if (!pending.empty()) r.dirty = true;
      return;
    }
  }
  if (r.studyPairCountMin && !r.studyPairCountMin->pendingPairs.empty()) {
    for (auto pair : r.studyPairCountMin->pendingPairs)
      r.affected[r.studyPairCountMin->person].insert(static_cast<vid_t>(pair >> 32));
    r.studyPairCountMin->clearPending();
  }
  if (r.endpointPairJoin && !r.endpointPairJoin->pendingPairs.empty()) {
    for (auto pair : r.endpointPairJoin->pendingPairs)
      r.affected[r.endpointPairJoin->source].insert(static_cast<vid_t>(pair >> 32));
    r.endpointPairJoin->pendingPairs.clear();
  }
  if (const auto producer = mirror_producer_.lock(); producer &&
      changes.size() >= 4096 && r.initialized && !r.full && !r.dirty &&
      producer->source_runtime_) {
    const auto& source = *producer->source_runtime_;
    if (source.mirrorBatch == changes.data() && source.initialized && !source.full &&
        (source.countDeltaReady || source.carrierPairsOnly)) {
      // Keep the keys in case another mutation invalidates the mirror before
      // publication. The normal mirror path clears them after its writeback.
      const auto anchorLabel = r.nodeLabels.at(r.anchor).size() == 1
          ? *r.nodeLabels.at(r.anchor).begin() : changes.front().identity.srcLabel;
      for (const auto& change : changes) {
        if (change.identity.srcLabel == anchorLabel)
          r.affected[anchorLabel].insert(change.identity.src);
        if (change.identity.dstLabel == anchorLabel)
          r.affected[anchorLabel].insert(change.identity.dst);
      }
      r.mirrorPending = true;
      r.dirty = true;
      return;
    }
  }
  if (r.mirrorPending) {
    // A second mutation invalidates the mirror, but the keys from its first
    // batch were retained above. The ordinary affected-key path can now
    // merge those keys with the current mutation.
    if (const auto producer = mirror_producer_.lock(); producer &&
        producer->source_runtime_) {
      auto& source = *producer->source_runtime_;
      source.mirrorBatch = nullptr;
      source.mirrorPublished = false;
      source.mirrorValueUpdates.clear();
      source.mirrorPresenceUpdates.clear();
    }
    r.mirrorPending = false;
  }
  if (r.sparseDateWindow && r.initialized && !r.full && !r.dirty &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); }) &&
      !std::getenv("NEUG_DISABLE_SPARSE_DATE_WINDOW") &&
      !std::getenv("NEUG_TEST_FAIL_SOURCE_REFRESH") &&
      std::all_of(changes.begin(), changes.end(), [&](const auto& change) {
        const auto& a = change.identity;
        const auto& b = changes.front().identity;
        return change.kind == changes.front().kind &&
               std::tie(a.edgeLabel, a.srcLabel, a.dstLabel) ==
                   std::tie(b.edgeLabel, b.srcLabel, b.dstLabel);
      }) && r.sparseDateWindowBatchCannotCreateInteraction(graph, ts, changes)) {
    // INSERT sees the post-write graph; DELETE sees the pre-delete graph.
    // Positive MATCH/SUM contributions cannot appear through a DELETE, and
    // the isolated seed proof rules them out in the post-state of an INSERT.
    bool defaults = true;
    const auto& table = changes.front().identity;
    if (table.edgeLabel == r.target && changes.front().kind == EdgeChangeKind::INSERT) {
      if (r.pairs.size() != 1 || r.pairs.front() !=
              std::pair{table.srcLabel, table.dstLabel}) {
        defaults = false;
      } else {
        const auto view = graph.GetGenericOutgoingGraphView(
            table.srcLabel, table.dstLabel, table.edgeLabel, ts);
        const auto schema = graph.schema().get_edge_schema(
            table.srcLabel, table.dstLabel, table.edgeLabel);
        const auto types = graph.schema().get_edge_properties_id(
            table.srcLabel, table.dstLabel, table.edgeLabel);
        std::vector<std::pair<EdgeDataAccessor, Property>> columns;
        for (const auto& name : r.columns) {
          const auto property = schema->get_property_index(name);
          columns.emplace_back(graph.GetEdgeDataAccessor(
              table.srcLabel, table.dstLabel, table.edgeLabel, name),
              get_default_value(types.at(property)));
        }
        for (const auto& change : changes) {
          const auto& edge = change.identity;
          if (edge.oeOffset < 0) { defaults = false; break; }
          const auto adjacent = view.get_edges(edge.src);
          if (!adjacent.start_ptr || adjacent.cfg.stride <= 0 ||
              static_cast<const char*>(adjacent.start_ptr) +
                      size_t(edge.oeOffset) * adjacent.cfg.stride >=
                  static_cast<const char*>(adjacent.end_ptr)) {
            defaults = false;
            break;
          }
          NbrIterator iterator;
          iterator.init(static_cast<const char*>(adjacent.start_ptr) +
                            size_t(edge.oeOffset) * adjacent.cfg.stride,
                        adjacent.end_ptr, adjacent.cfg, adjacent.timestamp,
                        adjacent.start_ptr);
          if (iterator == adjacent.end() || iterator.get_vertex() != edge.dst ||
              iterator.get_offset() != edge.oeOffset) {
            defaults = false;
            break;
          }
          for (const auto& [accessor, expected] : columns)
            if (accessor.get_data(iterator) != expected) {
              defaults = false;
              break;
            }
          if (!defaults) break;
        }
      }
    }
    if (defaults) {
      if (neug::fill::env(neug::fill::Flag::FillMaintenanceProfile))
        LOG(INFO) << "SparseDateWindowZeroBatch target=" << target_name_
                  << " events=" << changes.size();
      return;
    }
  }
  if (r.replyTreeCount && r.replyTreeCount->ready && !r.full) {
    auto& tree = *r.replyTreeCount;
    const bool supported = std::all_of(changes.begin(), changes.end(), [&](const auto& change) {
      const auto& edge = change.identity;
      return (edge.edgeLabel == tree.creator && edge.dstLabel == tree.person &&
              (edge.srcLabel == tree.comment || edge.srcLabel == tree.post)) ||
             (edge.edgeLabel == tree.reply && edge.srcLabel == tree.comment &&
              (edge.dstLabel == tree.comment || edge.dstLabel == tree.post));
    });
    if (supported) {
      tree.rememberAffected(graph, ts, changes, r.affected[tree.person]);
      tree.pending.insert(tree.pending.end(), changes.begin(), changes.end());
      r.dirty = true;
      return;
    }
    tree.rememberAffected(graph, ts, tree.pending, r.affected[tree.person]);
    tree.ready = false;
    tree.pending.clear();
    r.dirty = true;
  }
  if (r.queueFilteredCount(graph, ts, changes, pattern_ir_, max_maintenance_workers_)) {
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "anchored_degree", changes.size(), r.affected[r.target].size());
    return;
  }
  if (r.queueFilteredTwoHopCount(graph, ts, changes, pattern_ir_,
                                max_maintenance_workers_)) {
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "filtered_two_hop_count", changes.size(), r.affected[r.target].size());
    return;
  }
  // An unsupported two-hop mutation may still change the cached creator
  // multiset. The general refresh remains authoritative for that batch.
  if (r.filteredTwoHopCount) r.filteredCreatorCache.clear();
  r.filteredDeltaReady = false;
  r.filteredDeltas.clear();
  if (!r.distinctPath.empty()) {
    const bool profile =
        neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
    const auto started = profile ? std::chrono::steady_clock::now()
                                 : std::chrono::steady_clock::time_point{};
    r.dirty = true;
    if (!r.initialized || r.full) return;
    if (r.forestProofReady) {
      for (const auto& hop : r.pathHops(r.distinctPath[1], false, graph, ts, pattern_ir_)) {
        for (const auto& change : changes) {
          const auto& edge = change.identity;
          if (edge.edgeLabel != hop.edge ||
              (hop.outgoing ? edge.srcLabel : edge.dstLabel) != hop.from ||
              (hop.outgoing ? edge.dstLabel : edge.srcLabel) != hop.to) continue;
          const auto child = hop.outgoing ? edge.dst : edge.src;
          if (edge.oeOffset < 0 || child >= r.parentCounts.at(hop.to).size()) {
            r.forestProofReady = false;
            break;
          }
          auto& count = r.parentCounts.at(hop.to)[child];
          if (change.kind == EdgeChangeKind::INSERT) {
            if (count++ == 1) ++r.nonFunctionalParents;
          } else {
            if (!count) { r.forestProofReady = false; break; }
            if (count-- == 2) --r.nonFunctionalParents;
          }
        }
        if (!r.forestProofReady) break;
      }
    }
    const auto source_label = r.pairs.front().first;
    auto& affected = r.affected[source_label];
    std::vector<std::vector<SourceRuntime::Hop>> forward_hops;
    for (const auto& step : r.distinctPath)
      forward_hops.push_back(r.pathHops(step, false, graph, ts, pattern_ir_));
    auto matches = [](const auto& hop, const auto& edge) {
      return hop.edge == edge.edgeLabel &&
          hop.from == (hop.outgoing ? edge.srcLabel : edge.dstLabel) &&
          hop.to == (hop.outgoing ? edge.dstLabel : edge.srcLabel);
    };
    // Deduplicate during reachability and insert each source into the ordered
    // pending set once, even when many events share the same ancestors.
    // A bitset bounds dense scratch to one bit per VID; huge labels use sparse
    // membership instead. No cached reachability survives a graph mutation.
    struct Marks {
      explicit Marks(size_t domain) : dense(domain <= (size_t{1} << 27)),
          bits(dense ? (domain + 63) / 64 : 0, uint64_t{0}) {}
      bool insert(vid_t vertex) {
        if (!dense) return sparse.insert(vertex).second;
        auto& word = bits.at(static_cast<size_t>(vertex) / 64);
        const auto mask = uint64_t{1} << (vertex % 64);
        if (word & mask) return false;
        word |= mask;
        return true;
      }
      bool dense;
      std::vector<uint64_t> bits;
      phmap::flat_hash_set<vid_t> sparse;
    };
    using Node = std::pair<label_t, vid_t>;
    const size_t labels = graph.schema().vertex_label_frontier();
    std::vector<std::optional<Marks>> visited(labels);
    Marks source_marks(graph.LidNum(source_label));
    std::vector<vid_t> sources;
    std::vector<Node> queue;
    queue.reserve(std::min<size_t>(changes.size(), size_t{1} << 20));
    auto mark_source = [&](vid_t source) {
      if (source_marks.insert(source)) sources.push_back(source);
    };
    auto enqueue = [&](label_t label, vid_t vertex) {
      auto& marks = visited.at(label);
      if (!marks) marks.emplace(graph.LidNum(label));
      if (marks->insert(vertex)) queue.emplace_back(label, vertex);
    };
    for (size_t i = 0; i < forward_hops.size(); ++i)
      for (const auto& hop : forward_hops[i])
        for (const auto& change : changes) {
          const auto& edge = change.identity;
          const auto from = hop.outgoing ? edge.srcLabel : edge.dstLabel;
          if (!matches(hop, edge)) continue;
          const auto vertex = hop.outgoing ? edge.src : edge.dst;
          if (i == 0) mark_source(vertex);
          else enqueue(from, vertex);
        }
    const auto roots = r.pathHops(r.distinctPath[0], true, graph, ts, pattern_ir_);
    const auto parents = r.pathHops(r.distinctPath[1], true, graph, ts, pattern_ir_);
    std::vector<std::vector<const SourceRuntime::Hop*>> roots_by_label(labels), parents_by_label(labels);
    for (const auto& hop : roots) roots_by_label.at(hop.from).push_back(&hop);
    for (const auto& hop : parents) parents_by_label.at(hop.from).push_back(&hop);
    for (size_t at = 0; at < queue.size(); ++at) {
      const auto [label, vertex] = queue[at];
      for (const auto* hop : roots_by_label.at(label))
        for (auto source : hop->view.get_edges(vertex)) mark_source(source);
      for (const auto* hop : parents_by_label.at(label))
        for (auto parent : hop->view.get_edges(vertex)) enqueue(hop->to, parent);
    }
    std::sort(sources.begin(), sources.end());
    for (auto source : sources) affected.emplace_hint(affected.end(), source);
    if (profile)
      LOG(INFO) << "RecursiveAffectedProfile target=" << target_name_
                << " events=" << changes.size() << " visited=" << queue.size()
                << " sources=" << sources.size() << " scope=exact"
                << " total_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                       std::chrono::steady_clock::now() - started).count();
    return;
  }
  if (!r.countPath.empty()) {
    r.dirty = true;
    const auto& table = changes.front().identity;
    if (!r.initialized || r.full) { r.carrierPairsReady = false; return; }
    const bool no_pending_keys = std::all_of(r.affected.begin(), r.affected.end(),
        [](const auto& entry) { return entry.second.empty(); });
    if (table.edgeLabel == r.target && (no_pending_keys || r.carrierPairsOnly) &&
        std::all_of(changes.begin(), changes.end(), [&](const auto& change) {
          const auto& edge = change.identity;
          return edge.edgeLabel == table.edgeLabel && edge.srcLabel == r.pairs.front().first &&
                 edge.dstLabel == r.pairs.front().second && edge.oeOffset >= 0 &&
                 change.kind == changes.front().kind;
        })) {
      const bool profile =
          neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
      const auto started = std::chrono::steady_clock::now();
      const bool already_cached = r.carrierPairsReady;
      r.prepareCarrierPairs(graph, ts);
      r.preparePathCounts(graph, ts, pattern_ir_);
      if (no_pending_keys) r.changedCarrierSlots.clear();
      r.carrierPairsOnly = true;
      r.countDeltaReady = false;
      r.countDeltas.clear();
      r.secondaryCountDeltas.clear();
      const bool insert = changes.front().kind == EdgeChangeKind::INSERT;
      const auto source_domain = graph.LidNum(table.srcLabel);
      std::vector<uint8_t> touched_sources(source_domain <= (size_t{1} << 24) ? source_domain : 0, 0);
      const auto prepared = std::chrono::steady_clock::now();
      const auto workers_count = std::min<size_t>(std::max<size_t>(1, max_maintenance_workers_),
                                                 std::max<size_t>(1, changes.size() / 4096));
      const bool parallel = r.updateKnownCarrierPairs(changes, !insert || already_cached,
                                                       insert, workers_count, touched_sources);
      if (!parallel) for (const auto& change : changes) {
        const auto& edge = change.identity;
        const auto key = (uint64_t(edge.src) << 32) | edge.dst;
        auto [entry, added] = r.carrierPairKeys.try_emplace(key, r.carrierPairs.size());
        const auto slot = entry->second;
        if (added) {
          r.carrierPairs.emplace_back();
          r.carrierKeyOrder.push_back(key);
          r.carrierActive.push_back(0);
        }
        r.changedCarrierSlots.push_back(slot);
        if (!touched_sources.empty()) touched_sources.at(edge.src) = 1;
        else r.affected[edge.srcLabel].insert(edge.src);
        // INSERT is notified after the storage write, DELETE before it.
        if (insert && !already_cached) continue;
        auto& pair = r.carrierPairs[slot];
        if (insert) {
          if (pair.first < 0) pair.first = edge.oeOffset;
          else {
            pair.parallel.push_back(edge.oeOffset);
            r.parallelCarrierSources.insert(edge.src);
          }
        } else if (pair.first == edge.oeOffset) {
          pair.first = pair.parallel.empty() ? -1 : pair.parallel.back();
          if (!pair.parallel.empty()) pair.parallel.pop_back();
        } else {
          const auto found = std::find(pair.parallel.begin(), pair.parallel.end(), edge.oeOffset);
          if (found == pair.parallel.end()) THROW_RUNTIME_ERROR("Carrier cache lost a deleted physical edge");
          pair.parallel.erase(found);
        }
        r.carrierActive[slot] = pair.first >= 0;
      }
      // Source partitions already emit unique endpoint pairs for one batch.
      // Serial/new-key batches and pending batches still need deduplication.
      if (!parallel || !no_pending_keys) {
        std::sort(r.changedCarrierSlots.begin(), r.changedCarrierSlots.end());
        r.changedCarrierSlots.erase(std::unique(r.changedCarrierSlots.begin(), r.changedCarrierSlots.end()),
                                    r.changedCarrierSlots.end());
      }
      const auto updated = std::chrono::steady_clock::now();
      auto& affected = r.affected[table.srcLabel];
      for (size_t source = 0; source < touched_sources.size(); ++source)
        if (touched_sources[source]) affected.emplace_hint(affected.end(), source);
      if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_,
          insert ? "target_edge_initialize" : "target_edge_remove", changes.size(), r.changedCarrierSlots.size());
      if (profile)
        LOG(INFO) << "CarrierBatchProfile target=" << target_name_ << " events=" << changes.size()
                  << " pairs=" << r.changedCarrierSlots.size() << " parallel=" << parallel
                  << " workers=" << (parallel ? workers_count : 1)
                  << " prepare_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(prepared - started).count()
                  << " update_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(updated - prepared).count()
                  << " publish_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                         std::chrono::steady_clock::now() - updated).count();
      if (!mirror_consumer_.expired()) r.mirrorBatch = changes.data();
      return;
    }
    r.carrierPairsOnly = false;
    r.changedCarrierSlots.clear();
    if (table.edgeLabel == r.target) r.carrierPairsReady = false;
    if (CollectCarrierPathDeltas(graph, ts, changes)) {
      if (!mirror_consumer_.expired()) r.mirrorBatch = changes.data();
      return;
    }
    const auto source_label = r.pairs.front().first;
    // Once the event batch dwarfs the carrier domain, an all-key refresh is
    // cheaper than finding nearly every key through repeated reverse joins.
    if (changes.size() >= std::max<size_t>(4096, graph.LidNum(source_label) * 4)) {
      auto& affected = r.affected[source_label];
      graph.GetVertexSet(source_label, ts).foreach_vertex([&](vid_t source) {
        affected.emplace_hint(affected.end(), source);
      });
      return;
    }
    using Node = std::pair<label_t, vid_t>;
    auto matches = [&](size_t relation, const PhysicalEdgeIdentity& edge) {
      const auto& tables = r.hopTables[relation];
      return std::any_of(tables.begin(), tables.end(), [&](const auto& t) {
        return t.edge_label == edge.edgeLabel && t.src_label == edge.srcLabel &&
               t.dst_label == edge.dstLabel;
      });
    };
    for (const auto& change : changes)
      if (matches(r.countCarrier, change.identity))
        r.affected[change.identity.srcLabel].insert(change.identity.src);
    for (size_t position = 0; position < r.countPath.size(); ++position) {
      const auto& step = r.countPath[position];
      std::vector<Node> seeds;
      for (const auto& hop : r.pathHops(step, false, graph, ts, pattern_ir_)) {
        for (const auto& change : changes) {
          const auto& edge = change.identity;
          if (hop.edge != edge.edgeLabel ||
              (hop.outgoing ? hop.from : hop.to) != edge.srcLabel ||
              (hop.outgoing ? hop.to : hop.from) != edge.dstLabel) continue;
          seeds.emplace_back(hop.from, hop.outgoing ? edge.src : edge.dst);
        }
      }
      for (size_t at = position;; --at) {
        std::sort(seeds.begin(), seeds.end());
        seeds.erase(std::unique(seeds.begin(), seeds.end()), seeds.end());
        if (at == 0 || seeds.empty()) break;
        std::vector<Node> next;
        for (const auto& hop : r.pathHops(r.countPath[at - 1], true, graph, ts, pattern_ir_))
          for (const auto& [label, vertex] : seeds)
            if (label == hop.from)
              for (auto neighbor : hop.view.get_edges(vertex)) next.emplace_back(hop.to, neighbor);
        seeds = std::move(next);
      }
      for (const auto& [label, vertex] : seeds) r.affected[label].insert(vertex);
    }
    return;
  }
  if (r.derived && pattern_ir_.nodesInfo.size() == 2 &&
      pattern_ir_.relsInfo.size() == 1 &&
      pattern_ir_.relsInfo[0].relType != common::QueryRelType::NON_RECURSIVE &&
      pattern_ir_.relsInfo[0].edgeType != common::EdgeType::UNDIRECTED) {
    r.dirty = true;
    if (!r.initialized || r.full) return;
    const auto& rel = pattern_ir_.relsInfo[0];
    const auto physical_source = rel.edgeType == common::EdgeType::OUTGOING
                                     ? rel.srcNodeIdx : rel.dstNodeIdx;
    const bool carrier_traverses_out = r.anchor == physical_source;
    using Node = std::pair<label_t, vid_t>;
    struct ReverseHop {
      label_t from, to;
      GenericView view;
    };
    std::vector<ReverseHop> reverse_hops;
    for (const auto& table : r.hopTables[0]) {
      if (carrier_traverses_out)
        reverse_hops.push_back({table.dst_label, table.src_label,
            graph.GetGenericIncomingGraphView(table.dst_label, table.src_label,
                                               table.edge_label, ts)});
      else
        reverse_hops.push_back({table.src_label, table.dst_label,
            graph.GetGenericOutgoingGraphView(table.src_label, table.dst_label,
                                               table.edge_label, ts)});
    }
    std::map<label_t, std::vector<uint8_t>> visited;
    std::vector<Node> queue;
    queue.reserve(changes.size());
    auto enqueue = [&](label_t label, vid_t vertex) {
      auto [it, added] = visited.try_emplace(label);
      if (added) it->second.resize(graph.LidNum(label), 0);
      if (vertex >= it->second.size())
        THROW_RUNTIME_ERROR("Recursive source event has an invalid endpoint");
      if (!it->second[vertex]) {
        it->second[vertex] = 1;
        queue.emplace_back(label, vertex);
      }
    };
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      if (std::none_of(r.hopTables[0].begin(), r.hopTables[0].end(),
                      [&](const auto& table) {
                        return table.edge_label == edge.edgeLabel &&
                               table.src_label == edge.srcLabel &&
                               table.dst_label == edge.dstLabel;
                      }))
        continue;
      if (carrier_traverses_out) enqueue(edge.srcLabel, edge.src);
      else enqueue(edge.dstLabel, edge.dst);
    }
    // Every changed path passes through the changed edge's nearer endpoint.
    // Reverse reachability from that endpoint covers all affected source keys.
    // A single visited set handles overlapping subtrees, parallel edges and
    // cycles. Depth/predicate restrictions remain in the exact source query.
    for (size_t at = 0; at < queue.size(); ++at) {
      const auto [label, vertex] = queue[at];
      for (const auto& hop : reverse_hops)
        if (hop.from == label)
          for (auto parent : hop.view.get_edges(vertex)) enqueue(hop.to, parent);
    }
    std::sort(queue.begin(), queue.end());
    for (const auto& [label, vertex] : queue)
      if (r.nodeLabels[r.anchor].contains(label)) {
        auto& affected = r.affected[label];
        affected.emplace_hint(affected.end(), vertex);
      }
    return;
  }
  if (r.directCarrierEdges) {
    r.dirty = true;
    if (!r.initialized || r.full) return;
    using Node = std::pair<label_t, vid_t>;
    std::vector<Node> sources;
    for (size_t ri = 0; ri < pattern_ir_.relsInfo.size(); ++ri) {
      const auto& rel = pattern_ir_.relsInfo[ri];
      const bool anchorIsSource = (r.anchor == rel.srcNodeIdx) ==
                                 (rel.edgeType == common::EdgeType::OUTGOING);
      for (const auto& change : changes) {
        const auto& edge = change.identity;
        if (std::none_of(r.hopTables[ri].begin(), r.hopTables[ri].end(), [&](const auto& table) {
              return table.edge_label == edge.edgeLabel && table.src_label == edge.srcLabel &&
                     table.dst_label == edge.dstLabel;
            })) continue;
        const Node node = anchorIsSource ? Node{edge.srcLabel, edge.src} : Node{edge.dstLabel, edge.dst};
        if (r.nodeLabels[r.anchor].contains(node.first)) sources.push_back(node);
      }
    }
    std::sort(sources.begin(), sources.end());
    sources.erase(std::unique(sources.begin(), sources.end()), sources.end());
    for (const auto& [label, vertex] : sources) {
      auto& affected = r.affected[label];
      affected.emplace_hint(affected.end(), vertex);
    }
    return;
  }
  if (r.edgeCarrierOrder.empty()) {
    for (const auto& change : changes) {
      MarkSourceAffected(graph, ts, change.identity.srcLabel, change.identity.src);
      MarkSourceAffected(graph, ts, change.identity.dstLabel, change.identity.dst);
    }
    return;
  }
  r.dirty = true;
  if (!r.initialized || r.full)
    return;

  using Node = std::pair<label_t, vid_t>;
  std::vector<std::vector<Node>> seeds(r.nodeLabels.size());
  std::vector<std::map<label_t, std::vector<uint8_t>>> seedMarks(seeds.size());
  std::vector<phmap::flat_hash_set<uint64_t>> sparseSeedMarks(seeds.size());
  auto addSeed = [&](size_t position, Node node) {
    const auto [label, vertex] = node;
    const auto domain = graph.LidNum(label);
    if (domain <= (size_t{1} << 24)) {
      auto [entry, added] = seedMarks[position].try_emplace(label);
      if (added) entry->second.resize(domain, 0);
      if (vertex >= domain) THROW_RUNTIME_ERROR("Invalid source event endpoint");
      if (entry->second[vertex]) return;
      entry->second[vertex] = 1;
    } else if (!sparseSeedMarks[position].insert((uint64_t(label) << 32) | vertex).second) return;
    seeds[position].push_back(node);
  };
  for (size_t ri = 0; ri < pattern_ir_.relsInfo.size(); ++ri) {
    const auto& rel = pattern_ir_.relsInfo[ri];
    // In a tree, this endpoint's path to the carrier excludes the changed
    // edge. Bind the event to its actual pattern occurrence, rather than
    // treating both endpoints as every pattern node with a matching label.
    const auto near = r.edgeCarrierDepth[rel.srcNodeIdx] <
                              r.edgeCarrierDepth[rel.dstNodeIdx]
                          ? rel.srcNodeIdx
                          : rel.dstNodeIdx;
    auto bind = [&](Node src, Node dst) {
      if (r.nodeLabels[rel.srcNodeIdx].count(src.first) &&
          r.nodeLabels[rel.dstNodeIdx].count(dst.first))
        // A changed recursive hop can be internal to the named path.
        // Seed its near physical endpoint on the far pattern node, then
        // reverse-expand that recursive leg once for the entire batch.
        addSeed(r.recursiveCarrierTree && rel.relType != common::QueryRelType::NON_RECURSIVE
                  ? (near == rel.srcNodeIdx ? rel.dstNodeIdx : rel.srcNodeIdx)
                  : near, near == rel.srcNodeIdx ? src : dst);
    };
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      if (std::none_of(r.hopTables[ri].begin(), r.hopTables[ri].end(),
                       [&](const auto& table) {
                         return table.edge_label == edge.edgeLabel &&
                                table.src_label == edge.srcLabel &&
                                table.dst_label == edge.dstLabel;
                       }))
        continue;
      const Node src{edge.srcLabel, edge.src}, dst{edge.dstLabel, edge.dst};
      if (rel.edgeType != common::EdgeType::INCOMING)
        bind(src, dst);
      if (rel.edgeType != common::EdgeType::OUTGOING)
        bind(dst, src);
    }
  }
  // Reduce all batch seeds together, once per tree edge. Shared ancestors
  // and parallel edges are deduplicated before expanding the next hop.
  for (auto it = r.edgeCarrierOrder.rbegin(); it != r.edgeCarrierOrder.rend();
       ++it) {
    const auto position = *it;
    auto& current = seeds[position];
    if (position == r.anchor && !seedMarks[position].empty() && sparseSeedMarks[position].empty()) {
      // Dense membership already gives ascending keys. Scanning it avoids
      // sorting hundreds of thousands of randomly sampled carrier IDs.
      for (const auto& [label, marks] : seedMarks[position]) {
        auto& affected = r.affected[label];
        for (size_t vertex = 0; vertex < marks.size(); ++vertex)
          if (marks[vertex]) affected.emplace_hint(affected.end(), vertex);
      }
      continue;
    }
    std::sort(current.begin(), current.end());
    current.erase(std::unique(current.begin(), current.end()), current.end());
    if (position == r.anchor) {
      for (const auto& [label, vertex] : current) {
        auto& affected = r.affected[label];
        affected.emplace_hint(affected.end(), vertex);
      }
      continue;
    }
    if (current.empty())
      continue;
    const auto ri = r.parentRel[position];
    const auto& rel = pattern_ir_.relsInfo[ri];
    const auto parent = rel.srcNodeIdx == position ? rel.dstNodeIdx
                                                  : rel.srcNodeIdx;
    if (r.recursiveCarrierTree && rel.relType != common::QueryRelType::NON_RECURSIVE) {
      const auto hops = r.pathHops({size_t(ri), position, parent}, false, graph, ts, pattern_ir_);
      std::map<label_t, std::vector<uint8_t>> visited;
      std::vector<Node> queue;
      auto enqueue = [&](label_t label, vid_t vertex) {
        auto [entry, added] = visited.try_emplace(label);
        if (added) entry->second.resize(graph.LidNum(label), 0);
        if (vertex >= entry->second.size()) THROW_RUNTIME_ERROR("Invalid recursive source key");
        if (!entry->second[vertex]) {
          entry->second[vertex] = 1;
          queue.emplace_back(label, vertex);
        }
      };
      for (const auto& [label, vertex] : current) enqueue(label, vertex);
      // The exact query retains hop bounds and predicates. This conservative
      // closure only determines which complete source groups must be rebuilt.
      for (size_t at = 0; at < queue.size(); ++at) {
        const auto [label, vertex] = queue[at];
        for (const auto& hop : hops) if (hop.from == label)
          for (auto next : hop.view.get_edges(vertex)) enqueue(hop.to, next);
      }
      for (const auto& node : queue)
        if (r.nodeLabels[parent].contains(node.first)) addSeed(parent, node);
      continue;
    }
    const bool forward = rel.srcNodeIdx == position;
    const bool outgoing = rel.edgeType == common::EdgeType::UNDIRECTED ||
        (forward == (rel.edgeType == common::EdgeType::OUTGOING));
    const bool incoming = rel.edgeType == common::EdgeType::UNDIRECTED ||
        !outgoing;
    auto collect = [&](const auto& view, label_t from, label_t to) {
      if (!r.nodeLabels[parent].count(to))
        return;
      for (const auto& [label, vertex] : current)
        if (label == from)
          for (auto next : view.get_edges(vertex))
            addSeed(parent, {to, next});
    };
    for (const auto& table : r.hopTables[ri]) {
      if (outgoing && r.nodeLabels[position].count(table.src_label))
        collect(graph.GetGenericOutgoingGraphView(
                    table.src_label, table.dst_label, table.edge_label, ts),
                table.src_label, table.dst_label);
      if (incoming && r.nodeLabels[position].count(table.dst_label))
        collect(graph.GetGenericIncomingGraphView(
                    table.dst_label, table.src_label, table.edge_label, ts),
                table.dst_label, table.src_label);
    }
  }
}

bool PatternMaterializedIndex::RefreshFromSource(PropertyGraph& graph,
                                                 timestamp_t ts,
                                                 Allocator& alloc,
                                                 UpdateTransaction* txn,
                                                 bool force) {
  if (!source_runtime_ ||
      (!source_runtime_->dirty && source_runtime_->initialized))
    return false;
  auto& r = *source_runtime_;
  if (r.mirrorPending) {
    const auto producer = mirror_producer_.lock();
    if (!producer || !producer->source_runtime_ ||
        !producer->source_runtime_->mirrorPublished) {
      r.mirrorPending = false;
    }
  }
  if (r.replyTreeCount && !r.replyTreeCount->pending.empty() &&
      RefreshReplyTreeCount(graph, ts, txn)) return true;
  const bool publish = force || r.dirty;
  const bool full = r.full || !r.initialized;
  bool endpointSetVerified = full || r.endpointSetState->load();
  auto injectFailure = [&] {
    if (!publish || !neug::fill::env(neug::fill::TestHook::FailSourceRefresh))
      return false;
    const auto* target =
        neug::fill::env(neug::fill::TestHook::FailSourceRefreshTarget);
    return !target || target_name_ == target;
  };
  if (full) {
    if (r.generalNodeExtremum) {
      r.generalNodeExtremum->pending.clear();
      r.generalNodeExtremum->extraPending.clear();
    }
    if (r.generalRelExtremum) {
      r.generalRelExtremum->pending.clear();
      r.generalRelExtremum->extraPending.clear();
    }
    if (r.directNodeExtremum) r.directNodeExtremum->pending.clear();
    if (r.studyPairCountMin) r.studyPairCountMin->clearPending();
    if (r.endpointPairJoin) r.endpointPairJoin->pendingPairs.clear();
    r.mirrorPending = false;
    r.mirrorPublished = false;
    r.mirrorValueUpdates.clear();
    r.mirrorPresenceUpdates.clear();
    r.filteredDeltaReady = false;
    r.filteredDeltas.clear();
    r.filteredTagMatches.clear();
    r.filteredDateMatches.clear();
    r.filteredCreatorCache.clear();
    r.forestProofReady = false;
    r.carrierPairsReady = false;
    // An aborted mutation can have changed the independent count cache
    // before its base edges and materialized writes were rolled back.
    r.pathCountsReady = false;
  }
  if (!full && r.generalNodeExtremum &&
      (!r.generalNodeExtremum->pending.empty() ||
       !r.generalNodeExtremum->extraPending.empty()) &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [&](const auto& entry) {
                    return entry.first == r.target || entry.second.empty();
                  })) {
    auto& plan = *r.generalNodeExtremum;
    const auto& dirtyKeys = r.affected[r.target];
    size_t keys = 0;
    std::vector<vid_t> pendingKeys;
    pendingKeys.reserve(plan.pending.size() + plan.extraPending.size());
    for (const auto& [key, unused] : plan.pending) pendingKeys.push_back(key);
    for (const auto& [key, unused] : plan.extraPending)
      if (!plan.pending.contains(key)) pendingKeys.push_back(key);
    for (const auto key : pendingKeys) {
      if (dirtyKeys.contains(key)) continue;
      const auto main = plan.pending.find(key);
      const auto extra = plan.extraPending.find(key);
      if (txn) {
        if (main != plan.pending.end() &&
            !txn->UpdateVertexProperty(r.target, key, plan.targetProperty,
                                       main->second))
          THROW_RUNTIME_ERROR("Generic MIN/MAX write failed");
        if (extra != plan.extraPending.end())
          for (const auto& column : plan.extraColumns) {
            const auto found = extra->second.find(column.aggregateColumn);
            if (found != extra->second.end() &&
                !txn->UpdateVertexProperty(r.target, key,
                                           column.targetProperty, found->second))
              THROW_RUNTIME_ERROR("Generic MIN/MAX write failed");
          }
        if (!txn->UpdateVertexProperty(r.target, key, plan.presenceProperty,
                                       Property::from_int64(1)))
          THROW_RUNTIME_ERROR("Generic MIN/MAX write failed");
      } else {
        if (main != plan.pending.end())
          graph.UpdateVertexProperty(r.target, key, plan.targetProperty,
                                     main->second, ts);
        if (extra != plan.extraPending.end())
          for (const auto& column : plan.extraColumns) {
            const auto found = extra->second.find(column.aggregateColumn);
            if (found != extra->second.end())
              graph.UpdateVertexProperty(r.target, key,
                                         column.targetProperty, found->second, ts);
          }
        graph.UpdateVertexProperty(r.target, key, plan.presenceProperty,
                                   Property::from_int64(1), ts);
      }
      ++keys;
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after MIN/MAX writes");
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "GenericExtremumProfile target=" << target_name_
                << " keys=" << keys << " dirty_keys=" << dirtyKeys.size();
    plan.pending.clear();
    plan.extraPending.clear();
    if (dirtyKeys.empty()) {
      if (fill_registry_) fill_registry_->RecordSourceScope(target_name_, false, 0, 0);
      r.affected.clear();
      r.dirty = false;
      return true;
    }
  }
  if (!full && r.generalRelExtremum &&
      (!r.generalRelExtremum->pending.empty() ||
       !r.generalRelExtremum->extraPending.empty()) &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [&](const auto& entry) {
                    return entry.first == r.generalRelExtremum->source ||
                           entry.second.empty();
                  })) {
    auto& plan = *r.generalRelExtremum;
    auto& dirtySources = r.affected[plan.source];
    const auto outgoing = graph.GetGenericOutgoingGraphView(
        plan.source, plan.destination, r.target, ts);
    size_t written = 0;
    std::vector<uint64_t> pendingKeys;
    pendingKeys.reserve(plan.pending.size() + plan.extraPending.size());
    for (const auto& [key, unused] : plan.pending) pendingKeys.push_back(key);
    for (const auto& [key, unused] : plan.extraPending)
      if (!plan.pending.contains(key)) pendingKeys.push_back(key);
    for (const auto key : pendingKeys) {
      const auto source = static_cast<vid_t>(key >> 32);
      const auto destination = static_cast<vid_t>(key & 0xFFFFFFFF);
      if (dirtySources.contains(source)) continue;
      const auto main = plan.pending.find(key);
      const auto extra = plan.extraPending.find(key);
      int32_t offset = -1;
      size_t matches = 0;
      const auto adjacent = outgoing.get_edges(source);
      for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge)
        if (edge.get_vertex() == destination) {
          offset = edge.get_offset();
          ++matches;
        }
      if (matches != 1) {
        dirtySources.insert(source);
        continue;
      }
      if (txn) {
        if (main != plan.pending.end() &&
            !txn->UpdateEdgeProperty(plan.source, source, plan.destination,
                                     destination, r.target, offset, -1,
                                     plan.targetProperty, main->second))
          THROW_RUNTIME_ERROR("Generic relationship MIN/MAX write failed");
        if (extra != plan.extraPending.end())
          for (const auto& column : plan.extraColumns) {
            const auto found = extra->second.find(column.aggregateColumn);
            if (found != extra->second.end() &&
                !txn->UpdateEdgeProperty(plan.source, source, plan.destination,
                                         destination, r.target, offset, -1,
                                         column.targetProperty, found->second))
              THROW_RUNTIME_ERROR("Generic relationship MIN/MAX write failed");
          }
        if (!txn->UpdateEdgeProperty(plan.source, source, plan.destination,
                                     destination, r.target, offset, -1,
                                     plan.presenceProperty, Property::from_int64(1)))
          THROW_RUNTIME_ERROR("Generic relationship MIN/MAX write failed");
      } else {
        StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
        if (main != plan.pending.end())
          writer.UpdateEdgeProperty(plan.source, source, plan.destination,
                                    destination, r.target, offset, -1,
                                    plan.targetProperty, main->second);
        if (extra != plan.extraPending.end())
          for (const auto& column : plan.extraColumns) {
            const auto found = extra->second.find(column.aggregateColumn);
            if (found != extra->second.end())
              writer.UpdateEdgeProperty(plan.source, source, plan.destination,
                                        destination, r.target, offset, -1,
                                        column.targetProperty, found->second);
          }
        writer.UpdateEdgeProperty(plan.source, source, plan.destination,
                                  destination, r.target, offset, -1,
                                  plan.presenceProperty, Property::from_int64(1));
      }
      ++written;
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after MIN/MAX writes");
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "GenericExtremumProfile target=" << target_name_
                << " pairs=" << written << " dirty_sources=" << dirtySources.size();
    plan.pending.clear();
    plan.extraPending.clear();
    if (dirtySources.empty()) {
      if (fill_registry_) fill_registry_->RecordSourceScope(target_name_, false, 0, 0);
      r.affected.clear();
      r.dirty = false;
      return true;
    }
  }
  if (!full && r.directNodeExtremum &&
      !r.directNodeExtremum->pending.empty() &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); })) {
    auto& plan = *r.directNodeExtremum;
    const auto keys = plan.pending.size();
    for (const auto& [key, value] : plan.pending) {
      if (txn) {
        if (!txn->UpdateVertexProperty(r.target, key, plan.targetProperty, value) ||
            !txn->UpdateVertexProperty(r.target, key, plan.presenceProperty,
                                       Property::from_int64(1)))
          THROW_RUNTIME_ERROR("Direct MIN/MAX write failed");
      } else {
        graph.UpdateVertexProperty(r.target, key, plan.targetProperty, value, ts);
        graph.UpdateVertexProperty(r.target, key, plan.presenceProperty,
                                   Property::from_int64(1), ts);
      }
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after MIN/MAX writes");
    if (fill_registry_) fill_registry_->RecordSourceScope(
        target_name_, false, 0, 0);
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "DirectExtremumProfile target=" << target_name_
                << " keys=" << keys << " source_queries=0";
    plan.pending.clear();
    r.affected.clear();
    r.dirty = false;
    return true;
  }
  const bool profile = FillMaintenanceProfileEnabled();
  using SourceClock = std::chrono::steady_clock;
  const auto profile_start = profile ? SourceClock::now() : SourceClock::time_point{};
  int64_t query_ns = 0, materialize_ns = 0, write_ns = 0;
  size_t forest_keys = 0;
  if (!full && r.mirrorPending) {
    const auto producer = mirror_producer_.lock();
    const auto& source = *producer->source_runtime_;
    const auto [srcLabel, dstLabel] = r.pairs.front();
    const auto schema = graph.schema().get_edge_schema(srcLabel, dstLabel, r.target);
    for (const auto& name : r.columns) {
      const auto property = schema->get_property_index(name);
      const auto& updates = name == row_count_column_
          ? source.mirrorPresenceUpdates : source.mirrorValueUpdates;
      if (txn) {
        if (!txn->UpdateEdgePropertyBatch(srcLabel, dstLabel, r.target,
                                          property, updates, max_maintenance_workers_))
          THROW_RUNTIME_ERROR("Mirrored carrier COUNT write failed");
      } else {
        StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
        for (const auto& [src, dst, offset, value] : updates)
          writer.UpdateEdgeProperty(srcLabel, src, dstLabel, dst, r.target,
                                    offset, -1, property, value);
      }
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after mirrored writes");
    if (fill_registry_) fill_registry_->RecordSourceScope(
        target_name_, false, source.mirrorValueUpdates.size(),
        source.mirrorValueUpdates.size());
    r.rewriteState->store(source.rewriteState->load());
    r.affected.clear();
    r.dirty = false;
    r.mirrorPending = false;
    r.countDeltaReady = false;
    r.countDeltas.clear();
    r.secondaryCountDeltas.clear();
    producer->source_runtime_->mirrorPublished = false;
    producer->source_runtime_->mirrorValueUpdates.clear();
    producer->source_runtime_->mirrorPresenceUpdates.clear();
    return true;
  }
  if (!full && r.studyPairCountMin &&
      !r.studyPairCountMin->pendingPairs.empty()) {
    size_t evaluated = 0;
    const auto keys = r.studyPairCountMin->pendingPairs.size();
    if (!RefreshStudyPairCountMin(graph, ts, txn, evaluated)) {
      for (auto pair : r.studyPairCountMin->pendingPairs)
        r.affected[r.studyPairCountMin->person].insert(
            static_cast<vid_t>(pair >> 32));
      r.studyPairCountMin->clearPending();
      return RefreshFromSource(graph, ts, alloc, txn, force);
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after pair-MIN writes");
    if (fill_registry_) fill_registry_->RecordSourceScope(
        target_name_, false, keys, evaluated);
    if (fill_registry_) fill_registry_->RecordMaintenancePath(
        target_name_, "shared_neighbor_min", keys, evaluated);
    r.studyPairCountMin->clearPending();
    r.rewriteState->store(r.unsafeKeys.empty());
    r.affected.clear();
    r.dirty = false;
    return true;
  }
  if (!full && r.endpointPairJoin && !r.endpointPairJoin->pendingPairs.empty()) {
    size_t evaluated = 0, written = 0;
    const auto keys = r.endpointPairJoin->pendingPairs.size();
    if (!RefreshEndpointPairJoin(graph, ts, txn, evaluated, written)) {
      for (auto pair : r.endpointPairJoin->pendingPairs)
        r.affected[r.endpointPairJoin->source].insert(
            static_cast<vid_t>(pair >> 32));
      r.endpointPairJoin->pendingPairs.clear();
      return RefreshFromSource(graph, ts, alloc, txn, force);
    }
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after endpoint pair writes");
    if (fill_registry_) {
      fill_registry_->RecordSourceScope(target_name_, false, keys, evaluated);
      fill_registry_->RecordMaintenancePath(target_name_, "endpoint_pair", keys, written);
    }
    r.endpointPairJoin->pendingPairs.clear();
    r.rewriteState->store(r.unsafeKeys.empty());
    r.affected.clear();
    r.dirty = false;
    return true;
  }
  if (!full &&
      std::all_of(r.affected.begin(), r.affected.end(),
                  [](const auto& entry) { return entry.second.empty(); })) {
    if (!mirror_consumer_.expired() && r.mirrorBatch) r.mirrorPublished = true;
    r.dirty = false;
    r.countDeltaReady = false;
    r.countDeltas.clear();
    r.secondaryCountDeltas.clear();
    r.filteredDeltaReady = false;
    r.filteredDeltas.clear();
    return false;
  }
  if (full)
    r.unsafeKeys.clear();
  else
    for (const auto& [label, keys] : r.affected)
      for (auto key : keys)
        r.unsafeKeys.erase({label, key});
  size_t evaluatedRows = 0;
  r.dirty = true;
  if (!full && (r.filteredNodeCount || r.filteredTwoHopCount) && r.filteredDeltaReady) {
    const auto property = graph.schema().get_vertex_schema(r.target)->get_property_index(r.filteredValueColumn);
    const auto column = graph.GetVertexPropertyColumn(r.target, property);
    const auto presenceProperty = row_count_column_.empty() ? -1 :
        graph.schema().get_vertex_schema(r.target)->get_property_index(row_count_column_);
    const auto presenceColumn = presenceProperty < 0 ? nullptr :
        graph.GetVertexPropertyColumn(r.target, presenceProperty);
    std::vector<std::pair<vid_t, Property>> updates;
    std::vector<std::pair<vid_t, Property>> presence;
    updates.reserve(r.affected[r.target].size());
    for (auto key : r.affected[r.target]) {
      const auto old = column->get_prop(key);
      const __int128 next = (old.type() == DataTypeId::kEmpty ? 0 : old.as_int64()) +
                            static_cast<__int128>(r.filteredDeltas.at(key));
      if (next < 0 || next > std::numeric_limits<int64_t>::max())
        THROW_RUNTIME_ERROR("Filtered node COUNT out of range");
      const auto value = Property::from_int64(static_cast<int64_t>(next));
      if (old != value) updates.emplace_back(key, value);
      if (presenceColumn) {
        const auto exists = Property::from_int64(next != 0);
        if (presenceColumn->get_prop(key) != exists) presence.emplace_back(key, exists);
      }
    }
    if (txn) {
      if (!txn->UpdateVertexPropertyBatch(r.target, property, updates,
                                          updates.size() < 16384 ? 1 : max_maintenance_workers_))
        THROW_RUNTIME_ERROR("Filtered node COUNT writeback failed");
    } else {
      for (const auto& [key, value] : updates)
        graph.UpdateVertexProperty(r.target, key, property, value, ts);
    }
    if (!presence.empty()) {
      // Source-recomputed indexes store group presence, rather than the
      // visible COUNT value, in the hidden row-count column.
      if (txn) {
        if (!txn->UpdateVertexPropertyBatch(r.target, presenceProperty, presence,
                                            presence.size() < 16384 ? 1 : max_maintenance_workers_))
          THROW_RUNTIME_ERROR("Filtered node COUNT presence writeback failed");
      } else {
        for (const auto& [key, value] : presence)
          graph.UpdateVertexProperty(r.target, key, presenceProperty, value, ts);
      }
    }
    if (injectFailure()) THROW_RUNTIME_ERROR("Injected source refresh failure after materialized writes");
    if (fill_registry_) fill_registry_->RecordSourceScope(target_name_, false, updates.size(), updates.size());
    r.rewriteState->store(true);
    r.affected.clear(); r.dirty = false;
    r.filteredDeltaReady = false; r.filteredDeltas.clear();
    return true;
  }
  if (!full && (RefreshCarrierPathCounts(graph, ts, alloc, txn, evaluatedRows) ||
                RefreshRecursiveDistinctCounts(graph, ts, txn, evaluatedRows))) {
    if (injectFailure())
      THROW_RUNTIME_ERROR("Injected source refresh failure after materialized writes");
    size_t keys = 0;
    for (const auto& [label, vertices] : r.affected) keys += vertices.size();
    if (fill_registry_) fill_registry_->RecordSourceScope(target_name_, false, keys, evaluatedRows);
    if (profile)
      LOG(INFO) << "FillSourceProfile target=" << target_name_
                << " carrier_path=" << !r.countPath.empty()
                << " recursive_distinct=" << !r.distinctPath.empty()
                << " keys=" << keys << " rows=" << evaluatedRows
                << " total_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                    SourceClock::now() - profile_start).count();
    r.rewriteState->store(r.unsafeKeys.empty());
    r.affected.clear();
    r.dirty = false;
    r.countDeltaReady = false;
    r.countDeltas.clear();
    r.secondaryCountDeltas.clear();
    return true;
  }
  StorageReadInterface reader(graph, ts);
  execution::ParamsMap parameters;
  parameters.emplace(execution::kInternalNumThreadsParam,
                     execution::Value::INT32(1));
  auto evaluate = [&](execution::Pipeline& all, execution::Pipeline& keyed,
                      label_t label, const physical::PhysicalPlan* partitionPlan = nullptr,
                      std::vector<std::unique_ptr<execution::Pipeline>>* workerPipelines = nullptr) {
    auto run = [&](execution::Pipeline& pipeline) {
      const auto started = profile ? SourceClock::now() : SourceClock::time_point{};
      execution::OprTimer operatorTimer;
      auto result =
          pipeline.Execute(reader, execution::Context(), parameters, profile ? &operatorTimer : nullptr);
      if (profile) {
        std::ostringstream stages;
        operatorTimer.output("SourceOperator ", stages);
        LOG(INFO) << "SourceOperatorProfile target=" << target_name_ << '\n' << stages.str();
      }
      if (profile) query_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
          SourceClock::now() - started).count();
      if (!result)
        THROW_RUNTIME_ERROR("FILL source refresh failed: " +
                            result.error().ToString());
      return std::move(*result);
    };
    if (full)
      return run(all);
    std::vector<execution::Value> keys;
    keys.reserve(r.affected[label].size());
    for (auto vertex : r.affected[label])
      if (graph.IsValidLid(label, vertex, ts)) {
        auto key = reader.GetVertexId(label, vertex);
        keys.push_back(execution::property_to_value(key, DataType(key.type())));
      }
    if (keys.empty())
      return execution::Context();
    // Partition complete carrier groups, never partial SUMs. Every worker
    // runs the original keyed query with an independent pipeline and reader;
    // floating-point partial sums are never combined across workers.
    const size_t workers =
        partitionPlan &&
                !neug::fill::env(neug::fill::Flag::DisableParallelKeyedSource)
            ? std::min(max_maintenance_workers_,
                       keys.size() / (r.node ? 2048 : 1024))
            : 1;
    if (workers > 1) {
      const auto started = SourceClock::now();
      while (workerPipelines->size() + 1 < workers) {
        auto parsed = execution::PlanParser::get().parse_execute_pipeline_with_meta(
            graph.schema(), execution::ContextMeta(), *partitionPlan);
        if (!parsed) THROW_RUNTIME_ERROR("Cannot instantiate partitioned FILL source: " + parsed.error().ToString());
        workerPipelines->push_back(std::make_unique<execution::Pipeline>(std::move(parsed->first)));
      }
      std::vector<std::vector<execution::Value>> partitions(workers);
      for (size_t i = 0; i < keys.size(); ++i)
        partitions[i % workers].push_back(std::move(keys[i]));
      std::vector<execution::Context> contexts(workers);
      std::vector<execution::OprTimer> workerTimers(profile ? workers : 0);
      std::vector<std::exception_ptr> errors(workers);
      const auto keyType = std::get<0>(graph.schema().get_vertex_primary_key(label).at(0));
      auto execute = [&](size_t worker) {
        try {
          StorageReadInterface localReader(graph, ts);
          auto localParameters = parameters;
          localParameters.insert_or_assign("__neug_source_keys",
              execution::Value::LIST(keyType, std::move(partitions[worker])));
          auto& pipeline = worker == 0 ? keyed : *(*workerPipelines)[worker - 1];
          auto result = pipeline.Execute(localReader, execution::Context(), localParameters,
                                         profile ? &workerTimers[worker] : nullptr);
          if (!result) THROW_RUNTIME_ERROR("Partitioned FILL source failed: " + result.error().ToString());
          contexts[worker] = std::move(*result);
        } catch (...) { errors[worker] = std::current_exception(); }
      };
      // std::jthread joins already started workers if thread creation fails.
      std::vector<std::jthread> joiningThreads;
      for (size_t worker = 1; worker < workers; ++worker)
        joiningThreads.emplace_back(execute, worker);
      execute(0);
      for (auto& thread : joiningThreads) thread.join();
      for (const auto& error : errors) if (error) std::rethrow_exception(error);
      const auto executed = SourceClock::now();
      // A balanced concatenation copies each row O(log workers) times,
      // instead of repeatedly copying an ever-growing prefix.
      for (size_t stride = 1; stride < workers; stride *= 2) {
        for (size_t first = 0; first + stride < workers; first += 2 * stride) {
          auto& left = contexts[first];
          auto& right = contexts[first + stride];
          if (!right.row_num()) continue;
          if (!left.row_num()) { left = std::move(right); continue; }
          if (left.tag_ids != right.tag_ids)
            THROW_RUNTIME_ERROR("Partitioned FILL source output layout differs");
          const auto tags = left.tag_ids;
          left = left.union_ctx(right);
          left.tag_ids = tags;
          right = execution::Context();
        }
      }
      auto merged = std::move(contexts.front());
      const auto elapsed = std::chrono::duration_cast<std::chrono::nanoseconds>(SourceClock::now() - started).count();
      if (profile) {
        query_ns += elapsed;
        LOG(INFO) << "PartitionedSourceProfile target=" << target_name_ << " workers=" << workers
                  << " keys=" << keys.size() << " rows=" << merged.row_num() << " total_ns=" << elapsed
                  << " execute_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(executed - started).count()
                  << " merge_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(SourceClock::now() - executed).count();
        for (size_t worker = 0; worker < workers; ++worker) {
          std::ostringstream stages;
          workerTimers[worker].output("SourceOperator ", stages);
          LOG(INFO) << "SourceOperatorProfile target=" << target_name_ << " worker=" << worker << '\n' << stages.str();
        }
      }
      return merged;
    }
    parameters.insert_or_assign(
        "__neug_source_keys",
        execution::Value::LIST(
            std::get<0>(graph.schema().get_vertex_primary_key(label).at(0)),
            std::move(keys)));
    return run(keyed);
  };
  auto visitCarriers = [&](label_t label, const auto& visitor) {
    if (full)
      graph.GetVertexSet(label, ts).foreach_vertex(visitor);
    else
      for (auto vertex : r.affected[label])
        if (graph.IsValidLid(label, vertex, ts))
          visitor(vertex);
  };
  execution::Context context;
  if (r.node) {
    context = evaluate(*r.pipeline, *r.keyedPipeline, r.target,
                       r.partitionedNodePlan ? &*r.partitionedNodePlan : nullptr,
                       &r.keyedWorkers);
    evaluatedRows += context.row_num();
  }
  const size_t keys = r.node ? 1 : 2;
  std::vector<std::string> visible;
  for (const auto& name : r.columns)
    if (!name.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX))
      visible.push_back(name);
  if (context.row_num() && context.tag_ids.size() != keys + visible.size())
    THROW_RUNTIME_ERROR(
        "FILL source refresh output does not match its catalog");
  // get_elem() returns a temporary Value. A string Property is only a view,
  // so retain its bytes until every gathered row and key has been consumed.
  std::deque<std::string> ownedStrings;
  auto value = [&](size_t row, size_t column) {
    auto cell = context.get(context.tag_ids[column])->get_elem(row);
    auto property = execution::value_to_property(cell);
    if (property.type() == DataTypeId::kVarchar) {
      ownedStrings.emplace_back(property.as_string_view());
      return Property::from_string_view(ownedStrings.back());
    }
    return property;
  };
  label_t activeSource=0,activeDestination=0;
  auto values = [&](size_t row) {
    std::vector<Property> output;
    for (size_t i = 0; i < visible.size(); ++i) {
      auto cell=value(row, keys + i);
      auto expected =
          r.node
              ? graph.schema()
                    .get_vertex_schema(r.target)
                    ->property_types[graph.schema()
                                         .get_vertex_schema(r.target)
                                         ->get_property_index(visible[i])]
                    .id()
              : graph.schema()
                    .get_edge_schema(activeSource, activeDestination, r.target)
                    ->properties[graph.schema()
                                         .get_edge_schema(activeSource,
                                                          activeDestination,
                                                          r.target)
                                         ->get_property_index(visible[i])]
                    .id();
      if(cell.type()!=expected)
        THROW_RUNTIME_ERROR("FILL source value type differs from its target; rebuild with matching types");
      output.push_back(cell);
    }
    return output;
  };
  if (r.node) {
    // Retain source row offsets, not a separately allocated property vector
    // for every carrier. The context and ownedStrings outlive all writes.
    const auto materialize_started = profile ? SourceClock::now() : SourceClock::time_point{};
    const auto absent = std::numeric_limits<size_t>::max();
    const auto domain = graph.LidNum(r.target);
    // A bounded VID lookup avoids one hash allocation per source row when
    // the affected batch covers a substantial part of a compact label.
    const bool dense = domain <= (size_t{1} << 20) &&
                       domain <= std::max<size_t>(4096, context.row_num() * 16);
    std::vector<size_t> positions(dense ? domain : 0, absent);
    std::unordered_map<vid_t, size_t> rows;
    if (!dense)
      rows.reserve(context.row_num());
    for (size_t row = 0; row < context.row_num(); ++row) {
      vid_t node;
      if (!graph.get_lid(r.target, value(row, 0), node, ts))
        continue;
      const bool inserted = dense ? positions.at(node) == absent
                                  : rows.emplace(node, row).second;
      if (!inserted) {
        r.rewriteState->store(false);
        THROW_RUNTIME_ERROR(
            "NODE FILL requires one source row per carrier key");
      }
      if (dense)
        positions[node] = row;
    }
    const auto schema = graph.schema().get_vertex_schema(r.target);
    const auto& defaults =
        graph.schema().get_vertex_default_property_values(r.target);
    struct NodeColumn {
      int property;
      size_t sourcePosition;
      DataTypeId type;
      bool rowCount;
      std::shared_ptr<ColumnBase> column;
      std::vector<std::pair<vid_t, Property>> updates;
    };
    std::vector<NodeColumn> columns;
    columns.reserve(r.columns.size());
    for (const auto& name : r.columns) {
      const auto property = schema->get_property_index(name);
      const auto position = std::find(visible.begin(), visible.end(), name);
      columns.push_back({property, size_t(position - visible.begin()),
                         schema->property_types[property].id(),
                         name == row_count_column_,
                         graph.GetVertexPropertyColumn(r.target, property), {}});
      columns.back().updates.reserve(full ? domain : r.affected[r.target].size());
    }
    visitCarriers(r.target, [&](vid_t node) {
      size_t sourceRow = absent;
      if (dense)
        sourceRow = positions.at(node);
      else if (const auto found = rows.find(node); found != rows.end())
        sourceRow = found->second;
      for (auto& column : columns) {
        Property next;
        if (column.rowCount)
          next = Property::from_int64(sourceRow != absent);
        else if (sourceRow != absent && column.sourcePosition < visible.size())
          next = value(sourceRow, keys + column.sourcePosition);
        else
          // An absent source group restores the column's declared DEFAULT,
          // not the zero value of its physical type. Internal presence/state
          // columns retain their own explicit branch or schema default.
          next = defaults.at(column.property);
        if (next.type() != column.type)
          THROW_RUNTIME_ERROR(
              "FILL source value type differs from its target; rebuild with matching types");
        if (publish && column.column->get_prop(node) != next)
          column.updates.emplace_back(node, next);
      }
    });
    const auto write_started = profile ? SourceClock::now() : SourceClock::time_point{};
    if (profile) materialize_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
        write_started - materialize_started).count();
    for (const auto& column : columns) {
      if (column.updates.empty())
        continue;
      if (txn) {
        if (!txn->UpdateVertexPropertyBatch(r.target, column.property,
                                            column.updates,
                                            max_maintenance_workers_))
          THROW_RUNTIME_ERROR("FILL refresh vertex batch write failed");
      } else {
        StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
        for (const auto& [node, next] : column.updates)
          writer.UpdateVertexProperty(r.target, node, column.property, next);
      }
    }
    if (profile) write_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
        SourceClock::now() - write_started).count();
    r.rewriteState->store(true);
  } else {
    bool unique = true;
    for (const auto& [srcLabel, dstLabel] : r.pairs) {
      activeSource=srcLabel;activeDestination=dstLabel;
      const auto key = std::make_pair(srcLabel, dstLabel);
      if (!full && r.affected[srcLabel].empty())
        continue;
      if (!full && txn && r.forestPlans.contains(key) &&
          graph.schema().get_edge_properties(srcLabel, dstLabel, r.target).empty()) {
        const auto started = profile ? SourceClock::now() : SourceClock::time_point{};
        size_t entry_reads = 0, base_reads = 0;
        auto expected = resolveForestEndpoints(r.forestPlans.at(key), graph, ts,
                                                srcLabel, dstLabel, r.target,
                                                r.affected[srcLabel],
                                                &entry_reads, &base_reads);
        if (profile)
          LOG(INFO) << "ForestRootLookup target=" << target_name_
                    << " keys=" << r.affected[srcLabel].size()
                    << " lower=" << r.forestPlans.at(key).lower
                    << " upper=" << r.forestPlans.at(key).upper
                    << " unbounded=" << r.forestPlans.at(key).unbounded
                    << " parent_entries=" << entry_reads
                    << " base_reads=" << base_reads;
        if (fill_registry_)
          fill_registry_->RecordForestRootLookup(target_name_, entry_reads,
                                                 base_reads);
        if (profile) query_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
            SourceClock::now() - started).count();
        if (expected) {
          forest_keys += r.affected[srcLabel].size();
          evaluatedRows += expected->size();
          auto outgoing = graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, r.target, ts);
          struct Removed { vid_t source, destination; int32_t offset; };
          std::vector<Removed> removed;
          std::vector<std::tuple<vid_t,vid_t,std::vector<Property>>> added;
          size_t next = 0;
          for (auto source : r.affected[srcLabel]) {
            const bool has_root = next < expected->size() && (*expected)[next].first == source;
            const auto root = has_root ? (*expected)[next++].second : kInvalidVid;
            bool retained = false;
            // Keep physical offsets for removals, including duplicate stale rows.
            const auto edges = outgoing.get_edges(source);
            for (auto it = edges.begin(); it != edges.end(); ++it) {
              if (has_root && !retained && it.get_vertex() == root) retained = true;
              else removed.push_back({source,it.get_vertex(),it.get_offset()});
            }
            if (has_root && !retained) added.emplace_back(source,root,std::vector<Property>{});
          }
          const auto write_started = profile ? SourceClock::now() : SourceClock::time_point{};
          std::vector<std::pair<vid_t, int32_t>> outgoingRemoved, incomingRemoved;
          outgoingRemoved.reserve(removed.size());
          incomingRemoved.reserve(removed.size());
          for (const auto& edge : removed) {
            outgoingRemoved.emplace_back(edge.source, edge.offset);
            incomingRemoved.emplace_back(edge.destination, -1);
          }
          if (!outgoingRemoved.empty()) {
            auto status = txn->BatchDeleteEdges(srcLabel, dstLabel, r.target,
                                                outgoingRemoved, incomingRemoved);
            if (!status.ok())
              THROW_RUNTIME_ERROR("Forest source edge deletion failed: " +
                                  status.ToString());
          }
          if (!added.empty()) {
            auto status = txn->BatchAddEdges(srcLabel,dstLabel,r.target,added);
            if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
          }
          if (profile) write_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
              SourceClock::now() - write_started).count();
          // Every reachable vertex had at most one parent and no cycle. Thus
          // bag and DISTINCT endpoint multiplicities agree for these keys.
          continue;
        }
      }
      context = evaluate(*r.pairPipelines.at(key),
                         *r.keyedPairPipelines.at(key), srcLabel,
                         r.partitionedPairPlans.contains(key) ? &r.partitionedPairPlans.at(key) : nullptr,
                         &r.keyedPairWorkers[key]);
      evaluatedRows += context.row_num();
      if (context.row_num() && context.tag_ids.size() != keys + visible.size())
        THROW_RUNTIME_ERROR("FILL source output does not match its catalog");
      if (r.derived && r.columns.empty()) {
        auto& proofs = full ? r.pairProofs : r.keyedPairProofs;
        if (!proofs.at(key)) {
          unique = false;
          r.unsafeKeys.insert({std::numeric_limits<label_t>::max(),
                               std::numeric_limits<vid_t>::max()});
        } else {
          auto proof = evaluate(*r.pairProofs.at(key),
                                *r.keyedPairProofs.at(key), srcLabel);
          std::map<vid_t, int64_t> difference;
          auto add = [&](const execution::Context& data, int sign) {
            for (size_t row = 0; row < data.row_num(); ++row) {
              auto cell = data.get(data.tag_ids.at(0))->get_elem(row);
              vid_t id;
              if (graph.get_lid(srcLabel, execution::value_to_property(cell),
                                id, ts))
                difference[id] += sign;
            }
          };
          add(proof, 1);
          add(context, -1);
          for (const auto& [id, count] : difference)
            if (count)
              r.unsafeKeys.insert({srcLabel, id});
        }
      }
      // Proven two-key aggregates have one numeric value per endpoint pair.
      // Keep compact rows and a direct lookup instead of allocating a tree
      // node, a property vector and a second visited-tree node for every row.
      const auto targetSchema = graph.schema().get_edge_schema(srcLabel, dstLabel, r.target);
      if (!full && r.derived && txn && r.partitionedPairPlans.contains(key) && visible.size() == 1 &&
          std::all_of(targetSchema->properties.begin(), targetSchema->properties.end(), [](const auto& type) {
            return type.id() == DataTypeId::kInt64 || type.id() == DataTypeId::kDouble;
          })) {
        const auto preparedStart = profile ? SourceClock::now() : SourceClock::time_point{};
        struct Row {
          vid_t source = kInvalidVid, destination = kInvalidVid;
          Property aggregate;
          bool seen = false;
        };
        std::vector<Row> rows(context.row_num());
        phmap::flat_hash_map<uint64_t, size_t> positions;
        positions.reserve(context.row_num());
        const auto valueType = targetSchema->properties[targetSchema->get_property_index(visible.front())].id();
        const auto sourceColumn = context.row_num() ? context.get(context.tag_ids[0]) : nullptr;
        const auto destinationColumn = context.row_num() ? context.get(context.tag_ids[1]) : nullptr;
        const auto aggregateColumn = context.row_num() ? context.get(context.tag_ids[2]) : nullptr;
        const bool numericKeys = sourceColumn && destinationColumn && aggregateColumn &&
            sourceColumn->elem_type().id() == DataTypeId::kInt64 &&
            destinationColumn->elem_type().id() == DataTypeId::kInt64 &&
            aggregateColumn->elem_type().id() == valueType;
        const auto prepareWorkers = numericKeys
            ? std::max<size_t>(1, std::min(max_maintenance_workers_, context.row_num() / 8192)) : 1;
        std::vector<std::exception_ptr> prepareErrors(prepareWorkers);
        auto prepare = [&](size_t worker) {
          try {
            for (size_t row = rows.size() * worker / prepareWorkers;
                 row < rows.size() * (worker + 1) / prepareWorkers; ++row) {
              auto cell = [&](size_t column) {
                if (!numericKeys) return value(row, column);
                const auto& data = column == 0 ? sourceColumn : column == 1 ? destinationColumn : aggregateColumn;
                return execution::value_to_property(data->get_elem(row));
              };
              vid_t source, destination;
              if (!graph.get_lid(srcLabel, cell(0), source, ts) ||
                  !graph.get_lid(dstLabel, cell(1), destination, ts)) continue;
              const auto aggregate = cell(2);
              if (aggregate.type() != valueType)
                THROW_RUNTIME_ERROR("FILL source value type differs from its target; rebuild with matching types");
              rows[row] = {source, destination, aggregate};
            }
          } catch (...) { prepareErrors[worker] = std::current_exception(); }
        };
        std::vector<std::jthread> prepareThreads;
        for (size_t worker = 1; worker < prepareWorkers; ++worker) prepareThreads.emplace_back(prepare, worker);
        prepare(0);
        for (auto& thread : prepareThreads) thread.join();
        for (const auto& error : prepareErrors) if (error) std::rethrow_exception(error);
        bool uniqueRows = true;
        for (size_t i = 0; i < rows.size(); ++i) {
          const auto& row = rows[i];
          if (row.source == kInvalidVid) continue;
          if (!positions.emplace((uint64_t(row.source) << 32) | row.destination, i).second) {
            uniqueRows = false;
            break;
          }
        }
        // Unexpected duplicate source keys retain the general bag/lifecycle
        // handling below. No materialized state has changed at this point.
        if (uniqueRows) {
          struct Column {
            int property;
            EdgeDataAccessor accessor;
            bool aggregate;
            Property fallback;
            std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates;
          };
          std::vector<Column> columns;
          const auto names = graph.schema().get_edge_property_names(srcLabel, dstLabel, r.target);
          for (size_t property = 0; property < names.size(); ++property) {
            columns.push_back({targetSchema->get_property_index(names[property]),
                graph.GetEdgeDataAccessor(srcLabel, dstLabel, r.target, names[property]),
                names[property] == visible.front(),
                names[property] == row_count_column_ ? Property::from_int64(1)
                    : get_default_value(targetSchema->properties[property].id()), {}});
          }
          const auto outgoing = graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, r.target, ts);
          std::vector<std::pair<vid_t, int32_t>> removals, reverseRemovals;
          const std::vector<vid_t> sources(r.affected[srcLabel].begin(), r.affected[srcLabel].end());
          const auto diffWorkers = std::max<size_t>(1, std::min(max_maintenance_workers_, sources.size() / 2048));
          struct Changes {
            std::vector<std::pair<vid_t, int32_t>> outgoing, incoming;
            std::vector<std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>> updates;
          };
          std::vector<Changes> changes(diffWorkers);
          std::vector<std::exception_ptr> diffErrors(diffWorkers);
          for (auto& change : changes) change.updates.resize(columns.size());
          const auto& lookup = positions;
          auto diff = [&](size_t worker) {
            try {
              auto& change = changes[worker];
              for (size_t i = sources.size() * worker / diffWorkers;
                   i < sources.size() * (worker + 1) / diffWorkers; ++i) {
                const auto source = sources[i];
                if (!graph.IsValidLid(srcLabel, source, ts)) continue;
                const auto adjacent = outgoing.get_edges(source);
                for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
                  const auto found = lookup.find((uint64_t(source) << 32) | edge.get_vertex());
                  if (found == lookup.end() || rows[found->second].seen) {
                    change.outgoing.emplace_back(source, edge.get_offset());
                    change.incoming.emplace_back(edge.get_vertex(), -1);
                    continue;
                  }
                  // A source belongs to exactly one worker; all duplicate
                  // physical pairs and their expected row stay with it.
                  auto& row = rows[found->second];
                  row.seen = true;
                  for (size_t c = 0; c < columns.size(); ++c) {
                    const auto& column = columns[c];
                    const auto next = column.aggregate ? row.aggregate : column.fallback;
                    if (column.accessor.get_data(edge) != next)
                      change.updates[c].emplace_back(source, row.destination, edge.get_offset(), next);
                  }
                }
              }
            } catch (...) { diffErrors[worker] = std::current_exception(); }
          };
          std::vector<std::jthread> diffThreads;
          for (size_t worker = 1; worker < diffWorkers; ++worker) diffThreads.emplace_back(diff, worker);
          diff(0);
          for (auto& thread : diffThreads) thread.join();
          for (const auto& error : diffErrors) if (error) std::rethrow_exception(error);
          for (const auto& change : changes) {
            removals.insert(removals.end(), change.outgoing.begin(), change.outgoing.end());
            reverseRemovals.insert(reverseRemovals.end(), change.incoming.begin(), change.incoming.end());
            for (size_t c = 0; c < columns.size(); ++c) {
              auto& updates = columns[c].updates;
              updates.insert(updates.end(), change.updates[c].begin(), change.updates[c].end());
            }
          }
          std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
          for (const auto& row : rows) if (row.source != kInvalidVid && !row.seen) {
            std::vector<Property> properties;
            properties.reserve(columns.size());
            for (const auto& column : columns)
              properties.push_back(column.aggregate ? row.aggregate : column.fallback);
            additions.emplace_back(row.source, row.destination, std::move(properties));
          }
          const auto writeStart = profile ? SourceClock::now() : SourceClock::time_point{};
          if (profile) materialize_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(writeStart - preparedStart).count();
          if (!removals.empty()) {
            auto status = txn->BatchDeleteEdges(srcLabel, dstLabel, r.target, removals, reverseRemovals);
            if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
          }
          for (const auto& column : columns)
            if (!txn->UpdateEdgePropertyBatch(srcLabel, dstLabel, r.target, column.property,
                                               column.updates, max_maintenance_workers_))
              THROW_RUNTIME_ERROR("Derived source property batch update failed");
          if (!additions.empty()) {
            auto status = txn->BatchAddEdges(srcLabel, dstLabel, r.target, additions);
            if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
          }
          if (profile) write_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(SourceClock::now() - writeStart).count();
          continue;
        }
      }
      using Key = std::pair<vid_t, vid_t>;
      const auto materialize_started = profile ? SourceClock::now() : SourceClock::time_point{};
      std::multimap<Key, std::vector<Property>> rows;
      for (size_t row = 0; row < context.row_num(); ++row) {
        vid_t src, dst;
        if (graph.get_lid(srcLabel, value(row, 0), src, ts) &&
            graph.get_lid(dstLabel, value(row, 1), dst, ts))
          rows.emplace(Key{src, dst}, values(row));
      }
      if (r.derived)
        for (auto it = rows.begin(); it != rows.end(); ++it)
          if (std::next(it) != rows.end() && std::next(it)->first == it->first)
            r.unsafeKeys.insert({srcLabel, it->first.first});
      if (profile) materialize_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
          SourceClock::now() - materialize_started).count();
      const auto names =
          graph.schema().get_edge_property_names(srcLabel, dstLabel, r.target);
      const auto edgeSchema =
          graph.schema().get_edge_schema(srcLabel, dstLabel, r.target);
      const auto types = edgeSchema->properties;
      const auto& defaults = graph.schema().get_edge_default_property_values(
          srcLabel, dstLabel, r.target);
      auto out =
          graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, r.target, ts);
      auto in =
          graph.GetGenericIncomingGraphView(dstLabel, srcLabel, r.target, ts);
      auto expectedProperty = [&](const std::vector<Property>& data,
                                  size_t property) {
        if (names[property] == row_count_column_)
          return Property::from_int64(1);
        auto position = std::find(visible.begin(), visible.end(), names[property]);
        return position != visible.end()
                   ? data[position - visible.begin()]
                   : defaults.at(edgeSchema->get_property_index(names[property]));
      };
      // A forced refresh after unrelated DDL need not delete/reinsert an
      // unchanged derived relation. Check complete values and multiplicity in
      // both CSRs before avoiding mutation and reverse-offset searches. Source
      // duplicate keys retain the established full replacement path.
      const bool sourceKeysUnique =
          std::adjacent_find(rows.begin(), rows.end(),
                             [](const auto& a, const auto& b) {
                               return a.first == b.first;
                             }) == rows.end();
      const bool exactPropertyEquality =
          std::all_of(types.begin(), types.end(), [](const auto& type) {
            switch (type.id()) {
              case DataTypeId::kInt32:
              case DataTypeId::kUInt32:
              case DataTypeId::kInt64:
              case DataTypeId::kUInt64:
              case DataTypeId::kBoolean:
              case DataTypeId::kVarchar:
                return true;
              default:
                return false;  // Preserve floating/special-type writeback.
            }
          });
      if (full && r.derived && sourceKeysUnique && exactPropertyEquality) {
        std::vector<EdgeDataAccessor> accessors;
        for (const auto& name : names)
          accessors.push_back(
              graph.GetEdgeDataAccessor(srcLabel, dstLabel, r.target, name));
        auto matches = [&](const GenericView& view, bool outgoing) {
          bool same = true;
          std::set<Key> seen;
          graph.GetVertexSet(outgoing ? srcLabel : dstLabel, ts)
              .foreach_vertex([&](vid_t anchor) {
                if (!same)
                  return;
                auto edges = view.get_edges(anchor);
                for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
                  const Key key = outgoing ? Key{anchor, edge.get_vertex()}
                                           : Key{edge.get_vertex(), anchor};
                  auto wanted = rows.find(key);
                  if (wanted == rows.end() || !seen.insert(key).second) {
                    same = false;
                    return;
                  }
                  for (size_t property = 0; property < names.size(); ++property) {
                    if (!(accessors[property].get_data(edge) ==
                          expectedProperty(wanted->second, property))) {
                      same = false;
                      return;
                    }
                  }
                }
              });
          return same && seen.size() == rows.size();
        };
        if (matches(out, true) && matches(in, false))
          continue;
      }
      if (!full && r.derived && sourceKeysUnique && txn) {
        // Recompute affected groups, but preserve every unchanged physical
        // row. Replacing all rows in a large Tag group performs millions of
        // unnecessary reverse-CSR searches and breaks stable carrier identity.
        struct Change {
          vid_t source, destination;
          int32_t offset;
          std::vector<std::pair<int, Property>> properties;
        };
        std::vector<EdgeDataAccessor> accessors;
        for (const auto& name : names)
          accessors.push_back(
              graph.GetEdgeDataAccessor(srcLabel, dstLabel, r.target, name));
        std::set<Key> seen;
        std::vector<Change> removals, updates;
        visitCarriers(srcLabel, [&](vid_t source) {
          const auto edges = out.get_edges(source);
          for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
            const Key key{source, edge.get_vertex()};
            auto wanted = rows.find(key);
            if (wanted == rows.end() || !seen.insert(key).second) {
              removals.push_back({source, key.second, edge.get_offset(), {}});
              continue;
            }
            Change update{source, key.second, edge.get_offset(), {}};
            for (size_t property = 0; property < names.size(); ++property) {
              auto next = expectedProperty(wanted->second, property);
              if (!(accessors[property].get_data(edge) == next))
                update.properties.emplace_back(
                    graph.schema()
                        .get_edge_schema(srcLabel, dstLabel, r.target)
                        ->get_property_index(names[property]),
                    next);
            }
            if (!update.properties.empty())
              updates.push_back(std::move(update));
          }
        });
        const auto write_started = profile ? SourceClock::now() : SourceClock::time_point{};
        std::vector<std::pair<vid_t, int32_t>> outgoingRemovals, incomingRemovals;
        outgoingRemovals.reserve(removals.size());
        incomingRemovals.reserve(removals.size());
        for (const auto& edge : removals) {
          outgoingRemovals.emplace_back(edge.source, edge.offset);
          // The physical batch API resolves the matching incoming offset
          // before notifying dependents, while retaining this outgoing row.
          incomingRemovals.emplace_back(edge.destination, -1);
        }
        if (!outgoingRemovals.empty()) {
          auto status = txn->BatchDeleteEdges(srcLabel, dstLabel, r.target,
                                              outgoingRemovals, incomingRemovals);
          if (!status.ok())
            THROW_RUNTIME_ERROR("Affected-source edge deletion failed: " +
                                status.ToString());
        }
        std::map<int, std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>> propertyBatches;
        for (const auto& edge : updates)
          for (const auto& [property, value] : edge.properties)
            propertyBatches[property].emplace_back(edge.source, edge.destination, edge.offset, value);
        for (const auto& [property, batch] : propertyBatches)
          if (!txn->UpdateEdgePropertyBatch(srcLabel, dstLabel, r.target,
                                            property, batch, max_maintenance_workers_))
            THROW_RUNTIME_ERROR("Affected-source property batch update failed");
        std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
        for (const auto& [key, data] : rows)
          if (!seen.contains(key)) {
            std::vector<Property> properties;
            for (size_t property = 0; property < names.size(); ++property)
              properties.push_back(expectedProperty(data, property));
            additions.emplace_back(key.first, key.second, std::move(properties));
          }
        if (!additions.empty()) {
          auto status = txn->BatchAddEdges(srcLabel, dstLabel, r.target, additions);
          if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
        }
        if (profile) write_ns += std::chrono::duration_cast<std::chrono::nanoseconds>(
            SourceClock::now() - write_started).count();
        continue;
      }
      std::vector<std::pair<vid_t, int32_t>> oe, ie;
      std::map<Key, size_t> multiplicity;
      visitCarriers(srcLabel, [&](vid_t src) {
        for (auto it = out.get_edges(src).begin();
             it != out.get_edges(src).end(); ++it) {
          const auto dst = it.get_vertex();
          execution::EdgeRecord record;
          record.src = src;
          record.dst = dst;
          record.dir = execution::Direction::kOut;
          record.prop = it.get_data_ptr();
          auto offsets = record_to_csr_offset_pair(out, in, record, types);
          oe.emplace_back(src, offsets.first);
          ie.emplace_back(dst, offsets.second);
          if (++multiplicity[{src, dst}] > 1 && !r.derived) {
            unique = false;
            r.unsafeKeys.insert({srcLabel, src});
          }
        }
      });
      if (!publish) {
        endpointSetVerified = false;
        continue;
      }
      if (r.derived) {
        if (txn) {
          auto status = txn->BatchDeleteEdges(srcLabel, dstLabel, r.target, oe, ie);
          if (!status.ok())
            THROW_RUNTIME_ERROR("FILL refresh edge deletion failed: " +
                                status.ToString());
        } else if (!oe.empty()) {
          StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
          auto status =
              writer.BatchDeleteEdges(srcLabel, dstLabel, r.target, oe, ie);
          if (!status.ok())
            THROW_RUNTIME_ERROR(status.ToString());
        }
        std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
        for (const auto& [key, data] : rows) {
          std::vector<Property> props;
          for (size_t i = 0; i < names.size(); ++i)
            props.push_back(expectedProperty(data, i));
          additions.emplace_back(key.first, key.second, std::move(props));
        }
        if (txn) {
          auto status = txn->BatchAddEdges(srcLabel, dstLabel, r.target, additions);
          if (!status.ok())
            THROW_RUNTIME_ERROR("FILL refresh edge insertion failed: " +
                                status.ToString());
        } else if (!additions.empty()) {
          if (fill_registry_)
            fill_registry_->CascadeBatchAddEdges(graph, ts, srcLabel, dstLabel,
                                                 r.target, additions, alloc);
          else
            graph.BatchAddEdges(srcLabel, dstLabel, r.target, additions, ts,
                                alloc);
        }
      } else {
        for (size_t i = 0; i < oe.size(); ++i) {
          const Key key{oe[i].first, ie[i].first};
          const auto row = rows.find(key);
          if (row != rows.end() && std::next(row) != rows.end() &&
              std::next(row)->first == key)
            THROW_RUNTIME_ERROR(
                "REL FILL requires one source row per endpoint key");
          for (const auto& name : r.columns) {
            const auto property =
                graph.schema()
                    .get_edge_schema(srcLabel, dstLabel, r.target)
                    ->get_property_index(name);
            const auto pos = std::find(visible.begin(), visible.end(), name);
            auto next = name == row_count_column_
                            ? Property::from_int64(row != rows.end())
                        : row != rows.end() && pos != visible.end()
                            ? row->second[pos - visible.begin()]
                            : defaults.at(property);
            if (txn) {
              if (!txn->UpdateEdgeProperty(srcLabel, key.first, dstLabel,
                                           key.second, r.target, oe[i].second,
                                           ie[i].second, property, next))
                THROW_RUNTIME_ERROR("FILL refresh edge write failed");
            } else {
              StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
              writer.UpdateEdgeProperty(srcLabel, key.first, dstLabel,
                                        key.second, r.target, oe[i].second,
                                        ie[i].second, property, next);
            }
          }
        }
      }
    }
    (void) unique;
    r.rewriteState->store(r.unsafeKeys.empty());
  }
  if (injectFailure())
    THROW_RUNTIME_ERROR("Injected source refresh failure after materialized writes");
  if (fill_registry_) {
    size_t keys = 0;
    for (const auto& [label, values] : r.affected)
      keys += values.size();
    fill_registry_->RecordSourceScope(target_name_, full, keys, evaluatedRows);
    if (profile) {
      LOG(INFO) << "FillSourceProfile target=" << target_name_
                << " full=" << full << " full_reason="
                << (full ? r.fullReason : "none")
                << " keys=" << keys << " rows=" << evaluatedRows
                << " forest_keys=" << forest_keys
                << " query_ns=" << query_ns << " materialize_ns=" << materialize_ns
                << " write_ns=" << write_ns << " total_ns="
                << std::chrono::duration_cast<std::chrono::nanoseconds>(
                       SourceClock::now() - profile_start).count();
    }
  }
  if (r.derived && r.columns.empty()) r.endpointSetState->store(endpointSetVerified);
  if (full && r.replyTreeCount) InitializeReplyTreeCount(graph, ts);
  if (full && r.sparseDateWindow) {
    r.sparseDateWindow->noInteraction =
        r.initializeSparseDateWindowNoInteraction(graph, ts);
    r.sparseDateWindow->cacheReady = true;
  }
  r.full = false;
  r.fullReason = "none";
  r.affected.clear();
  r.initialized = true;
  r.dirty = false;
  r.countDeltaReady = false;
  r.countDeltas.clear();
  r.secondaryCountDeltas.clear();
  return true;
}

void FillIndexMaintenanceRegistry::RefreshSourceQueries(PropertyGraph& graph,
                                                        timestamp_t ts,
                                                        Allocator& alloc,
                                                        UpdateTransaction* txn,
                                                        bool force) {
  static thread_local std::unordered_set<const FillIndexMaintenanceRegistry*>
      active;
  if (!active.insert(this).second)
    return;
  struct Reset {
    std::unordered_set<const FillIndexMaintenanceRegistry*>& active;
    const FillIndexMaintenanceRegistry* owner;
    ~Reset() { active.erase(owner); }
  } reset{active, this};
  std::vector<std::shared_ptr<PatternMaterializedIndex>> indexes;
  {
    std::lock_guard<std::mutex> guard(mutex_);
    // Scalar writes unrelated to every source still cross this barrier. Check
    // the same registry snapshot before constructing its dependency order.
    // Uninitialized sources remain work, including after rebuild or abort.
    if (std::none_of(maintainers_by_index_.begin(), maintainers_by_index_.end(),
                     [](const auto& entry) {
                       const auto& runtime = entry.second->source_runtime_;
                       return runtime && (runtime->dirty || !runtime->initialized);
                     }))
      return;
    for (const auto& [name, index] : maintainers_by_index_)
      indexes.push_back(index);
  }
  indexes = OrderMaintainersForMutation(indexes, false);
  // Repairs initiated by a read/reopen need the same undo and cascade path as
  // write transactions. They are internal writes to managed properties.
  std::unique_ptr<EmbeddedTransaction> repair;
  if (!txn) {
    repair = std::make_unique<EmbeddedTransaction>(
        graph, alloc, graph.GetQueryCache(), this, ts);
    txn = &repair->transaction;
  }
  for (size_t pass = 0; pass <= indexes.size(); ++pass) {
    bool refreshed = false;
    for (const auto& index : indexes) {
      const auto started=std::chrono::steady_clock::now();
      bool changed;
      {
        FillWritebackScope writeback(this, index->target_name(),
                                     FillWritebackKind::SourceRefresh);
        changed=index->RefreshFromSource(graph, ts, alloc, txn, force && pass == 0);
      }
      if(changed) RecordSourceRefreshTime(index->target_name(),
          std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now()-started).count());
      refreshed=changed||refreshed;
    }
    if (!refreshed) {
      if (repair && !repair->transaction.Commit())
        THROW_RUNTIME_ERROR("Source repair commit failed");
      return;
    }
  }
  THROW_RUNTIME_ERROR("Cyclic source-query FILL maintenance dependency");
}

bool FillIndexMaintenanceRegistry::HasSourceIndexes() {
  std::lock_guard<std::mutex> lock(mutex_);
  ensurePopulatedLocked();
  return std::any_of(maintainers_by_index_.begin(), maintainers_by_index_.end(),
      [](const auto& item) { return bool(item.second->source_runtime_); });
}

void FillIndexMaintenanceRegistry::InvalidateSourceQueries() {
  std::lock_guard<std::mutex> lock(mutex_);
  for (const auto& [name, index] : maintainers_by_index_) {
    index->directed_count_cache_.reset();
    if (index->source_runtime_) {
      index->source_runtime_->dirty = true;
      index->source_runtime_->requireFull("registry_invalidation");
      if (index->source_runtime_->sparseDateWindow)
        index->source_runtime_->sparseDateWindow->cacheReady = false;
      index->source_runtime_->mirrorPending = false;
      index->source_runtime_->mirrorPublished = false;
      index->source_runtime_->mirrorValueUpdates.clear();
      index->source_runtime_->mirrorPresenceUpdates.clear();
      index->source_runtime_->filteredCreatorCache.clear();
      if (index->source_runtime_->generalRelExtremum) {
        index->source_runtime_->generalRelExtremum->pending.clear();
        index->source_runtime_->generalRelExtremum->extraPending.clear();
      }
      if (index->source_runtime_->generalNodeExtremum) {
        index->source_runtime_->generalNodeExtremum->pending.clear();
        index->source_runtime_->generalNodeExtremum->extraPending.clear();
      }
      if (index->source_runtime_->directNodeExtremum)
        index->source_runtime_->directNodeExtremum->pending.clear();
      if (index->source_runtime_->studyPairCountMin)
        index->source_runtime_->studyPairCountMin->clearPending();
      if (index->source_runtime_->endpointPairJoin)
        index->source_runtime_->endpointPairJoin->pendingPairs.clear();
      if (index->source_runtime_->replyTreeCount) {
        index->source_runtime_->replyTreeCount->ready = false;
        index->source_runtime_->replyTreeCount->pending.clear();
      }
      index->source_runtime_->endpointSetState->store(false);
      index->source_runtime_->rewriteState->store(false);
    }
  }
}

}  // namespace neug
