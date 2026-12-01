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
#include "neug/execution/common/operators/retrieve/path_expand_impl.h"
#include "neug/execution/utils/params.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;


// ---------------------------------------------------------------------------
// buildTraversalPlans — BFS expansion + verify-step ordering
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::buildTraversalPlans() {
  const auto& nodesInfo = pattern_ir_.nodesInfo;
  const auto& relsInfo = pattern_ir_.relsInfo;
  const size_t numNodes = nodesInfo.size();
  const size_t numEdges = relsInfo.size();

  for (size_t j = 0; j < numEdges; ++j) {
    for (label_t eventLabel : path_edges_[j].edge_labels) {
      CompiledTraversalPlan plan;
      plan.eventEdgeIdx = static_cast<uint32_t>(j);
      plan.eventSrcNodePos = static_cast<uint32_t>(relsInfo[j].srcNodeIdx);
      plan.eventDstNodePos = static_cast<uint32_t>(relsInfo[j].dstNodeIdx);
      plan.edgeLabel = eventLabel;
      plan.edgeIsOutgoing = path_edges_[j].is_outgoing;

    std::vector<bool> bound(numNodes, false);
    bound[plan.eventSrcNodePos] = true;
    bound[plan.eventDstNodePos] = true;

    std::queue<uint32_t> expandQueue;
    expandQueue.push(plan.eventSrcNodePos);
    expandQueue.push(plan.eventDstNodePos);

    while (!expandQueue.empty()) {
      uint32_t u = expandQueue.front();
      expandQueue.pop();

      for (size_t ei = 0; ei < numEdges; ++ei) {
        if (ei == j)
          continue;
        const auto& rel = relsInfo[ei];
        uint32_t v = UINT32_MAX;

        if (rel.srcNodeIdx == u && !bound[rel.dstNodeIdx]) {
          v = static_cast<uint32_t>(rel.dstNodeIdx);
        } else if (rel.dstNodeIdx == u && !bound[rel.srcNodeIdx]) {
          v = static_cast<uint32_t>(rel.srcNodeIdx);
        }

        if (v != UINT32_MAX) {
          bound[v] = true;
          TraversalStep step;
          step.edgeIdx = static_cast<uint32_t>(ei);
          step.srcNodePos = u;
          step.dstNodePos = v;
          plan.steps.push_back(step);
          expandQueue.push(v);
        }
      }
    }

    // Verify steps: edges with both endpoints already bound.
    for (size_t ei = 0; ei < numEdges; ++ei) {
      if (ei == j)
        continue;
      bool alreadyCovered = false;
      for (const auto& step : plan.steps) {
        if (step.edgeIdx == ei) {
          alreadyCovered = true;
          break;
        }
      }
      if (!alreadyCovered) {
        TraversalStep step;
        step.edgeIdx = static_cast<uint32_t>(ei);
        step.srcNodePos = static_cast<uint32_t>(relsInfo[ei].srcNodeIdx);
        step.dstNodePos = static_cast<uint32_t>(relsInfo[ei].dstNodeIdx);
        plan.steps.push_back(step);
      }
    }

      traversal_plans_.push_back(std::move(plan));
    }
  }
}

// ---------------------------------------------------------------------------
// CompleteAnchoredMatch — layer-based fan-out with 4-way dispatch
// ---------------------------------------------------------------------------

// A vertex may reappear at another depth on a WALK. Deduplicate within
// each layer so cycles preserve all legal lengths without enumerating paths.
std::vector<std::set<PatternMaterializedIndex::WalkEndpoint>>
PatternMaterializedIndex::WalkLayers(PropertyGraph& graph, timestamp_t ts,
    uint32_t edgeIdx, WalkEndpoint start, bool forward, uint32_t upper, bool includeLonger) const {
  std::vector<std::set<WalkEndpoint>> layers{{start}};
  for (uint32_t depth = 0; depth < upper; ++depth) {
    std::set<WalkEndpoint> next;
    for (const auto& [label, vid] : layers.back()) {
      auto neighbors = TraversePatternEdge(graph, ts, edgeIdx, label, vid, forward, true);
      next.insert(neighbors.begin(), neighbors.end());
    }
    if (next.empty()) break;
    layers.push_back(std::move(next));
  }
  // For an open upper bound, the last layer represents every length at
  // least upper. Keep earlier layers exact so a short path alone never
  // qualifies, even when the same vertex occurs at several depths.
  if (includeLonger && layers.size() - 1 == upper) {
    auto& reachable = layers.back();
    std::vector<WalkEndpoint> pending(reachable.begin(), reachable.end());
    for (size_t i = 0; i < pending.size(); ++i) {
      const auto [label, vid] = pending[i];
      for (auto next : TraversePatternEdge(graph, ts, edgeIdx, label, vid, forward, true))
        if (reachable.insert(next).second) pending.push_back(next);
    }
  }
  return layers;
}

std::vector<PatternMaterializedIndex::WalkEndpoint>
PatternMaterializedIndex::UniquePathEndpoints(PropertyGraph& graph, timestamp_t ts,
    uint32_t idx, WalkEndpoint start, bool forward, const PhysicalEdgeIdentity* required) const {
  const auto& rel = pattern_ir_.relsInfo[idx];
  const auto& hop = path_edges_[idx];
  const auto [lower, upper] = bounded_extremum_walks_.at(idx);
  execution::PathExpandParams params{};
  params.hop_lower = lower;
  params.hop_upper = upper + 1;
  params.opt = rel.relType == common::QueryRelType::VARIABLE_LENGTH_TRAIL
      ? execution::PathOpt::kTrail : execution::PathOpt::kSimple;
  params.dir = rel.edgeType == common::EdgeType::UNDIRECTED ? execution::Direction::kBoth
      : (rel.edgeType == common::EdgeType::OUTGOING) == forward
          ? execution::Direction::kOut : execution::Direction::kIn;
  for (const auto& [src, dst] : hop.physical_label_pairs)
    for (auto label : hop.edge_labels)
      if (graph.schema().has_edge_label(src, dst, label)) params.labels.emplace_back(src, dst, label);
  std::set<WalkEndpoint> endpoints;
  StorageReadInterface reader(graph, ts);
  execution::visit_unique_paths(reader, params, {start.first, start.second},
      [&](const auto& vertices, const auto& edges) {
        if (required && std::none_of(edges.begin(), edges.end(), [&](const auto& edge) {
          return edge.label.src_label == required->srcLabel && edge.label.dst_label == required->dstLabel &&
                 edge.label.edge_label == required->edgeLabel && edge.src == required->src && edge.dst == required->dst &&
                 (required->oeOffset < 0 || edge.oe_offset < 0 || required->oeOffset == edge.oe_offset) &&
                 (required->ieOffset < 0 || edge.ie_offset < 0 || required->ieOffset == edge.ie_offset);
        })) return;
        endpoints.emplace(vertices.back().label_, vertices.back().vid_);
      });
  return {endpoints.begin(), endpoints.end()};
}

std::vector<std::pair<label_t, vid_t>>
PatternMaterializedIndex::TraversePatternEdge(PropertyGraph& graph,
                                              timestamp_t ts, uint32_t edgeIdx,
                                              label_t startLabel,
                                              vid_t startVid,
                                              bool logicalForward, bool singleHop) const {
  const auto& rel = pattern_ir_.relsInfo[edgeIdx];
  const auto& hop = path_edges_[edgeIdx];
  const bool recursive = !singleHop && rel.relType != common::QueryRelType::NON_RECURSIVE;
  if (recursive && ast_runtime_ && ast_runtime_->unique_path_occurrences.contains(edgeIdx))
    return UniquePathEndpoints(graph, ts, edgeIdx, {startLabel, startVid}, logicalForward);
  if (recursive && bounded_extremum_walks_.contains(edgeIdx)) {
    const auto [lower, upper] = bounded_extremum_walks_.at(edgeIdx);
    const bool unbounded = upper == UINT32_MAX;
    auto layers = WalkLayers(graph, ts, edgeIdx, {startLabel, startVid}, logicalForward,
                             unbounded ? lower : upper, unbounded);
    std::set<WalkEndpoint> endpoints;
    for (size_t depth = lower; depth < layers.size(); ++depth)
      endpoints.insert(layers[depth].begin(), layers[depth].end());
    return {endpoints.begin(), endpoints.end()};
  }
  StorageReadInterface reader(graph, ts);
  auto predicate = ast_runtime_ && ast_runtime_->recursive_edge_predicate
      ? ast_runtime_->recursive_edge_predicate->bind(&reader, {}) : nullptr;
  auto accepts = [&](const execution::LabelTriplet& table, vid_t src, vid_t dst, const void* data) {
    return !predicate || predicate->Cast<execution::EdgeExprBase>()
                             .eval_edge(table, src, dst, data).IsTrue();
  };
  const bool undirected = rel.edgeType == common::EdgeType::UNDIRECTED;
  const bool storedForward = rel.edgeType == common::EdgeType::OUTGOING
                                 ? logicalForward
                                 : !logicalForward;

  std::vector<std::pair<label_t, vid_t>> result;
  std::queue<std::pair<label_t, vid_t>> pending;
  std::unordered_map<label_t, std::unordered_set<vid_t>> visited;
  auto add = [&](label_t label, vid_t vid) {
    if (visited[label].insert(vid).second) {
      result.emplace_back(label, vid);
      pending.emplace(label, vid);
    }
  };

  if (recursive) {
    // The BI recursive FILL patterns use *0.., so the start binding is a
    // valid zero-length endpoint as well.
    add(startLabel, startVid);
  } else {
    pending.emplace(startLabel, startVid);
    // Do not seed the result-dedup set with the start binding. A valid
    // non-recursive self-loop (for example ROOT_POST(post, post)) has the same
    // label and VID at both endpoints and still has to be returned.
  }

  bool expanded_start = false;
  while (!pending.empty()) {
    auto [currentLabel, currentVid] = pending.front();
    pending.pop();
    if (!recursive && expanded_start)
      break;
    expanded_start = true;

    auto addNeighbor = [&](label_t label, vid_t vid) {
      if (recursive) {
        add(label, vid);
      } else if (visited[label].insert(vid).second) {
        result.emplace_back(label, vid);
      }
    };

    for (const auto& [storedSrc, storedDst] : hop.physical_label_pairs) {
      for (auto edgeLabel : hop.edge_labels) {
        if (!graph.schema().has_edge_label(storedSrc, storedDst, edgeLabel))
          continue;
        if ((storedForward || undirected) && currentLabel == storedSrc) {
          auto view = graph.GetGenericOutgoingGraphView(storedSrc, storedDst,
                                                        edgeLabel, ts);
          for (auto it = view.get_edges(currentVid).begin();
               it != view.get_edges(currentVid).end(); ++it) {
            if (!recompute_excluded_edges_.empty() && recompute_excluded_edges_.contains(
                    PhysicalEdgeIdentity{edgeLabel, storedSrc, storedDst, currentVid, *it, it.get_offset()})) continue;
            if (accepts({storedSrc, storedDst, edgeLabel}, currentVid, *it, it.get_data_ptr()))
              addNeighbor(storedDst, *it);
          }
        }
        if ((!storedForward || undirected) && currentLabel == storedDst) {
          auto view = graph.GetGenericIncomingGraphView(storedDst, storedSrc,
                                                        edgeLabel, ts);
          for (auto it = view.get_edges(currentVid).begin();
               it != view.get_edges(currentVid).end(); ++it) {
            if (!recompute_excluded_incoming_.empty() && recompute_excluded_incoming_.contains(
                    PhysicalEdgeIdentity{edgeLabel, storedSrc, storedDst, *it, currentVid, it.get_offset()})) continue;
            if (accepts({storedSrc, storedDst, edgeLabel}, *it, currentVid, it.get_data_ptr()))
              addNeighbor(storedSrc, *it);
          }
        }
      }
    }
  }
  return result;
}

// Shared step runner: expands a partial-binding layer through a compiled
// step sequence (expand + verify steps).
std::vector<PatternMaterializedIndex::Derivation>
PatternMaterializedIndex::RunTraversalSteps(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<TraversalStep>& steps,
    std::vector<Derivation> currentLayer) {
  for (const auto& step : steps) {
    std::vector<Derivation> nextLayer;
    const auto& rel = pattern_ir_.relsInfo[step.edgeIdx];
    const bool logicalForward = step.srcNodePos == rel.srcNodeIdx;
    const auto& allowedDstLabels = node_all_labels_[step.dstNodePos];

    for (const auto& deriv : currentLayer) {
      const vid_t srcVid = deriv.nodeVids[step.srcNodePos];
      const label_t srcLabel = deriv.nodeLabels[step.srcNodePos];
      if (srcVid == kInvalidVid ||
          srcLabel == std::numeric_limits<label_t>::max()) {
        continue;
      }

      const vid_t boundDst = deriv.nodeVids[step.dstNodePos];
      const label_t boundDstLabel = deriv.nodeLabels[step.dstNodePos];
      auto emit = [&](label_t label, vid_t vid,
                      const PhysicalEdgeIdentity* identity) {
        if (std::find(allowedDstLabels.begin(), allowedDstLabels.end(), label) ==
            allowedDstLabels.end() ||
            (boundDst != kInvalidVid &&
             (vid != boundDst ||
              (boundDstLabel != std::numeric_limits<label_t>::max() &&
               label != boundDstLabel))))
          return;
        Derivation next = deriv;
        next.nodeVids[step.dstNodePos] = vid;
        next.nodeLabels[step.dstNodePos] = label;
        if (identity != nullptr) {
          next.relationIdentities.resize(pattern_ir_.relsInfo.size());
          const auto& previous = next.relationIdentities[step.edgeIdx];
          if (previous.valid() && !(previous == *identity))
            return;
          next.relationIdentities[step.edgeIdx] = *identity;
        }
        nextLayer.push_back(std::move(next));
      };
      if (rel.relType == common::QueryRelType::NON_RECURSIVE) {
        // Enumerate physical edges. Equal endpoint bindings still represent
        // distinct bag witnesses when the relation has parallel edges.
        const auto& hop = path_edges_[step.edgeIdx];
        const bool outgoing = rel.edgeType == common::EdgeType::OUTGOING
                                  ? logicalForward : !logicalForward;
        const bool undirected = rel.edgeType == common::EdgeType::UNDIRECTED;
        for (const auto& [storedSrc, storedDst] : hop.physical_label_pairs) {
          for (label_t edgeLabel : hop.edge_labels) {
            // A label union (e.g. Comment_replyOf_Post|Comment_replyOf_Comment)
            // pairs every endpoint pair with every edge label; only some of
            // these triplets exist, and a view on the others throws.
            if (!graph.schema().has_edge_label(storedSrc, storedDst, edgeLabel))
              continue;
            auto enumerateOutgoing = [&](vid_t source, bool reverse) {
              auto edges = graph.GetGenericOutgoingGraphView(
                  storedSrc, storedDst, edgeLabel, ts).get_edges(source);
              for (auto it = edges.begin(); it != edges.end(); ++it) {
                if (reverse && it.get_vertex() != srcVid)
                  continue;
                PhysicalEdgeIdentity identity{
                    edgeLabel, storedSrc, storedDst, source, it.get_vertex(),
                    it.get_offset(), -1, it.get_data_ptr()};
                if (!recompute_excluded_edges_.empty() && recompute_excluded_edges_.contains(identity)) continue;
                emit(reverse ? storedSrc : storedDst,
                     reverse ? source : it.get_vertex(), &identity);
              }
            };
            if ((outgoing || undirected) && srcLabel == storedSrc)
              enumerateOutgoing(srcVid, false);
            if ((!outgoing || undirected) && srcLabel == storedDst) {
              // Obtain candidate sources from incoming CSR, then enumerate
              // outgoing entries for canonical identities and property data.
              // Incoming/outgoing payload addresses need not be equal.
              std::unordered_set<vid_t> sources;
              auto incoming = graph.GetGenericIncomingGraphView(
                  storedDst, storedSrc, edgeLabel, ts).get_edges(srcVid);
              for (auto it = incoming.begin(); it != incoming.end(); ++it)
                sources.insert(it.get_vertex());
              for (vid_t source : sources)
                enumerateOutgoing(source, true);
            }
          }
        }
      } else {
        for (const auto& [label, vid] : TraversePatternEdge(
                 graph, ts, step.edgeIdx, srcLabel, srcVid, logicalForward))
          emit(label, vid, nullptr);
      }
    }

    deduplicateDerivations(nextLayer);
    currentLayer = std::move(nextLayer);
    if (currentLayer.empty())
      break;
  }
  return currentLayer;
}

std::vector<PatternMaterializedIndex::Derivation>
PatternMaterializedIndex::CompleteAnchoredMatch(PropertyGraph& graph,
                                                timestamp_t ts, size_t planIdx,
                                                vid_t src, vid_t dst,
                                                label_t src_label,
                                                label_t dst_label,
                                                const PhysicalEdgeIdentity* event) {
  const auto& plan = traversal_plans_[planIdx];
  const size_t numNodes = node_labels_.size();

  // Registry dispatch normally performs this physical edge-table filter. Keep
  // the check here as a second line of defense for direct/future callers: local
  // VIDs from different vertex-label tables are not interchangeable.
  const auto& event_hop = path_edges_[plan.eventEdgeIdx];
  const auto& event_rel = pattern_ir_.relsInfo[plan.eventEdgeIdx];
  const auto edge_type = event_rel.edgeType;
  bool event_table_matches = false;
  for (const auto& [stored_src, stored_dst] : event_hop.physical_label_pairs) {
    if (stored_src == src_label && stored_dst == dst_label) {
      event_table_matches = true;
      break;
    }
  }
  if (!event_table_matches)
    return {};
  if (event_rel.relType == common::QueryRelType::NON_RECURSIVE &&
      plan.eventSrcNodePos == plan.eventDstNodePos &&
      (src != dst || src_label != dst_label))
    return {};
  PhysicalEdgeIdentity physicalEvent;
  const bool filteredEvent = ast_runtime_ && ast_runtime_->recursive_edge_predicate;
  if (event_rel.relType == common::QueryRelType::NON_RECURSIVE || filteredEvent) {
    auto adjacency = graph.GetGenericOutgoingGraphView(
        src_label, dst_label, plan.edgeLabel, ts).get_edges(src);
    size_t matches = 0;
    for (auto it = adjacency.begin(); it != adjacency.end(); ++it) {
      if (it.get_vertex() != dst ||
          (event != nullptr && event->oeOffset >= 0 && it.get_offset() != event->oeOffset))
        continue;
      physicalEvent = {plan.edgeLabel, src_label, dst_label, src, dst,
          it.get_offset(), event ? event->ieOffset : -1, it.get_data_ptr()};
      ++matches;
    }
    if (matches == 0)
      return {};
    if (filteredEvent) {
      StorageReadInterface reader(graph, ts);
      auto bound = ast_runtime_->recursive_edge_predicate->bind(&reader, {});
      if (!bound->Cast<execution::EdgeExprBase>()
               .eval_edge({src_label, dst_label, plan.edgeLabel}, src, dst,
                          physicalEvent.propertyData).IsTrue())
        return {};
    }
    if (matches > 1)
      THROW_RUNTIME_ERROR("FILL maintenance on parallel edges requires a physical event identity");
  }

  if (event_rel.relType == common::QueryRelType::NON_RECURSIVE &&
      event_rel.edgeType != common::EdgeType::UNDIRECTED) {
    EdgeChange change;
    change.identity = physicalEvent;
    change.propertyData = physicalEvent.propertyData;
    auto pipelineDerivations = MatchAnchoredBatchWithPipeline(
        graph, ts, planIdx, EdgeChangeBatch{change});
    if (pipelineDerivations.has_value())
      return std::move(*pipelineDerivations);
  }

  auto labelAllowed = [&](uint32_t nodePos, label_t label) {
    const auto& allowed = node_all_labels_[nodePos];
    return std::find(allowed.begin(), allowed.end(), label) != allowed.end();
  };

  if (event_rel.relType != common::QueryRelType::NON_RECURSIVE) {
    // A changed base edge can occur anywhere inside the recursive path. Bind
    // every logical source that reaches its first endpoint and every logical
    // destination reachable from its second endpoint, then complete the rest
    // of the pattern. The graph contains the edge for both notification paths
    // (INSERT after write, DELETE before write).
    struct OrientedEvent {
      label_t logicalStartLabel;
      vid_t logicalStartVid;
      label_t logicalEndLabel;
      vid_t logicalEndVid;
    };
    std::vector<OrientedEvent> orientations;
    if (edge_type == common::EdgeType::OUTGOING ||
        edge_type == common::EdgeType::UNDIRECTED) {
      orientations.push_back({src_label, src, dst_label, dst});
    }
    if (edge_type == common::EdgeType::INCOMING ||
        edge_type == common::EdgeType::UNDIRECTED) {
      orientations.push_back({dst_label, dst, src_label, src});
    }

    std::vector<Derivation> complete;
    for (const auto& orientation : orientations) {
      const auto completePair = [&](WalkEndpoint source, WalkEndpoint destination) {
          if (plan.eventSrcNodePos == plan.eventDstNodePos && source != destination) return;
          const auto [sourceLabel, sourceVid] = source;
          const auto [destinationLabel, destinationVid] = destination;
          if (!labelAllowed(plan.eventSrcNodePos, sourceLabel) ||
              !labelAllowed(plan.eventDstNodePos, destinationLabel)) return;
          Derivation init;
          init.nodeVids.resize(numNodes, kInvalidVid);
          init.nodeLabels.resize(numNodes, std::numeric_limits<label_t>::max());
          init.nodeVids[plan.eventSrcNodePos] = sourceVid;
          init.nodeLabels[plan.eventSrcNodePos] = sourceLabel;
          init.nodeVids[plan.eventDstNodePos] = destinationVid;
          init.nodeLabels[plan.eventDstNodePos] = destinationLabel;
          std::vector<Derivation> layer = {std::move(init)};
          layer = RunTraversalSteps(graph, ts, plan.steps, std::move(layer));
          complete.insert(complete.end(),
                          std::make_move_iterator(layer.begin()),
                          std::make_move_iterator(layer.end()));
      };
      if (bounded_extremum_walks_.contains(plan.eventEdgeIdx)) {
        const auto [lower, upper] = bounded_extremum_walks_.at(plan.eventEdgeIdx);
        if (upper == 0) continue;
        const bool unbounded = upper == UINT32_MAX;
        const auto sideDepth = unbounded ? lower - 1 : upper - 1;
        auto prefixes = WalkLayers(graph, ts, plan.eventEdgeIdx,
            {orientation.logicalStartLabel, orientation.logicalStartVid}, false, sideDepth, unbounded);
        if (ast_runtime_ && ast_runtime_->unique_path_occurrences.contains(plan.eventEdgeIdx)) {
          // A prefix and suffix can each be legal yet reuse the same vertex
          // or physical edge when joined. Verify the complete local path,
          // including membership of the changed edge.
          std::set<WalkEndpoint> sources;
          for (const auto& layer : prefixes) sources.insert(layer.begin(), layer.end());
          PhysicalEdgeIdentity changed{plan.edgeLabel, src_label, dst_label, src, dst};
          for (auto source : sources) {
            if (!labelAllowed(plan.eventSrcNodePos, source.first)) continue;
            for (auto destination : UniquePathEndpoints(graph, ts, plan.eventEdgeIdx, source,
                     true, event ? event : &changed))
              completePair(source, destination);
          }
          continue;
        }
        auto suffixes = WalkLayers(graph, ts, plan.eventEdgeIdx,
            {orientation.logicalEndLabel, orientation.logicalEndVid}, true, sideDepth, unbounded);
        for (size_t i = 0; i < prefixes.size(); ++i)
          for (size_t j = lower > i + 1 ? lower - i - 1 : 0;
               j < suffixes.size() && (unbounded || i + j + 1 <= upper); ++j)
            for (auto source : prefixes[i])
              for (auto destination : suffixes[j]) completePair(source, destination);
      } else {
        auto sources = TraversePatternEdge(graph, ts, plan.eventEdgeIdx,
            orientation.logicalStartLabel, orientation.logicalStartVid, false);
        auto destinations = TraversePatternEdge(graph, ts, plan.eventEdgeIdx,
            orientation.logicalEndLabel, orientation.logicalEndVid, true);
        for (auto source : sources)
          for (auto destination : destinations) completePair(source, destination);
      }
    }
    deduplicateDerivations(complete);
    FilterDerivationsByPredicate(graph, ts, complete);
    return complete;
  }

  Derivation init;
  init.relationIdentities.resize(pattern_ir_.relsInfo.size());
  init.relationIdentities[plan.eventEdgeIdx] = physicalEvent;
  init.nodeVids.resize(numNodes, kInvalidVid);
  init.nodeLabels.resize(numNodes, std::numeric_limits<label_t>::max());
  if (edge_type == common::EdgeType::INCOMING) {
    init.nodeVids[plan.eventSrcNodePos] = dst;
    init.nodeVids[plan.eventDstNodePos] = src;
    init.nodeLabels[plan.eventSrcNodePos] = dst_label;
    init.nodeLabels[plan.eventDstNodePos] = src_label;
  } else {
    init.nodeVids[plan.eventSrcNodePos] = src;
    init.nodeVids[plan.eventDstNodePos] = dst;
    init.nodeLabels[plan.eventSrcNodePos] = src_label;
    init.nodeLabels[plan.eventDstNodePos] = dst_label;
  }
  // Assign the actual endpoint labels reported by the change notification
  // instead of re-deriving them by scanning label-pair tables.  Scanning is
  // unreliable: local vertex IDs are reused across label tables (e.g. a
  // POST vid collides with a COMMENT vid), so a wrong-label table can
  // falsely match and mislabel the event endpoints, silently dropping
  // derivations (Issue 14 — IC5 missed decrements).
  // An undirected pattern edge represents both endpoint assignments.  Always
  // evaluate both orientations: a structurally non-empty first orientation
  // may later be eliminated by MATCH-WHERE (for example p1.id < p2.id <
  // p3.id), so using structural emptiness as the fallback condition silently
  // misses the valid swapped orientation.
  std::vector<Derivation> currentLayer;
  if (labelAllowed(plan.eventSrcNodePos, init.nodeLabels[plan.eventSrcNodePos]) &&
      labelAllowed(plan.eventDstNodePos, init.nodeLabels[plan.eventDstNodePos]))
    currentLayer.push_back(init);
  bool isEventUndirected = edge_type == common::EdgeType::UNDIRECTED;

  currentLayer =
      RunTraversalSteps(graph, ts, plan.steps, std::move(currentLayer));

  if (isEventUndirected) {
    Derivation swapped;
    swapped.relationIdentities = init.relationIdentities;
    swapped.nodeVids.resize(numNodes, kInvalidVid);
    swapped.nodeLabels.resize(numNodes, std::numeric_limits<label_t>::max());
    swapped.nodeVids[plan.eventSrcNodePos] = dst;  // n = parent
    swapped.nodeVids[plan.eventDstNodePos] = src;  // m = reply
    // Swap the labels: nodeLabels[n] = parent's label,
    //                  nodeLabels[m] = reply's label
    label_t replyLabel = init.nodeLabels[plan.eventSrcNodePos];
    label_t parentLabel = init.nodeLabels[plan.eventDstNodePos];
    if (parentLabel != std::numeric_limits<label_t>::max() &&
        replyLabel != std::numeric_limits<label_t>::max()) {
      swapped.nodeLabels[plan.eventSrcNodePos] = parentLabel;
      swapped.nodeLabels[plan.eventDstNodePos] = replyLabel;
    }

    std::vector<Derivation> fallbackLayer;
    if (labelAllowed(plan.eventSrcNodePos, swapped.nodeLabels[plan.eventSrcNodePos]) &&
        labelAllowed(plan.eventDstNodePos, swapped.nodeLabels[plan.eventDstNodePos]))
      fallbackLayer.push_back(std::move(swapped));
    fallbackLayer =
        RunTraversalSteps(graph, ts, plan.steps, std::move(fallbackLayer));
    currentLayer.insert(currentLayer.end(),
                        std::make_move_iterator(fallbackLayer.begin()),
                        std::make_move_iterator(fallbackLayer.end()));
  }

  deduplicateDerivations(currentLayer);
  FilterDerivationsByPredicate(graph, ts, currentLayer);
  return currentLayer;
}

// ---------------------------------------------------------------------------
// deduplicateDerivations
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::deduplicateDerivations(
    std::vector<Derivation>& derivations) {
  if (derivations.size() <= 1)
    return;
  std::sort(derivations.begin(), derivations.end(),
            [](const Derivation& a, const Derivation& b) {
              if (a.nodeVids != b.nodeVids)
                return a.nodeVids < b.nodeVids;
              if (a.nodeLabels != b.nodeLabels)
                return a.nodeLabels < b.nodeLabels;
              return a.relationIdentities < b.relationIdentities;
            });
  auto last = std::unique(derivations.begin(), derivations.end(),
                          [](const Derivation& a, const Derivation& b) {
                            return a.nodeVids == b.nodeVids &&
                                   a.nodeLabels == b.nodeLabels &&
                                   a.relationIdentities ==
                                       b.relationIdentities;
                          });
  derivations.erase(last, derivations.end());
}

// ---------------------------------------------------------------------------
// buildNodeTraversalPlans — per-node completion plans (property propagation)
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::buildNodeTraversalPlans() {
  const auto& relsInfo = pattern_ir_.relsInfo;
  const size_t numNodes = node_labels_.size();
  const size_t numEdges = relsInfo.size();

  node_traversal_plans_.assign(numNodes, {});

  for (size_t p = 0; p < numNodes; ++p) {
    std::vector<TraversalStep>& steps = node_traversal_plans_[p];

    std::vector<bool> bound(numNodes, false);
    bound[p] = true;

    // BFS: expand over edges adjacent to already-bound nodes.
    std::queue<uint32_t> expandQueue;
    expandQueue.push(static_cast<uint32_t>(p));
    while (!expandQueue.empty()) {
      uint32_t u = expandQueue.front();
      expandQueue.pop();
      for (size_t ei = 0; ei < numEdges; ++ei) {
        const auto& rel = relsInfo[ei];
        uint32_t v = UINT32_MAX;
        if (rel.srcNodeIdx == u && !bound[rel.dstNodeIdx]) {
          v = static_cast<uint32_t>(rel.dstNodeIdx);
        } else if (rel.dstNodeIdx == u && !bound[rel.srcNodeIdx]) {
          v = static_cast<uint32_t>(rel.srcNodeIdx);
        }
        if (v != UINT32_MAX) {
          bound[v] = true;
          TraversalStep step;
          step.edgeIdx = static_cast<uint32_t>(ei);
          step.srcNodePos = u;
          step.dstNodePos = v;
          steps.push_back(step);
          expandQueue.push(v);
        }
      }
    }

    // Verify steps: edges with both endpoints bound.
    for (size_t ei = 0; ei < numEdges; ++ei) {
      bool alreadyCovered = false;
      for (const auto& step : steps) {
        if (step.edgeIdx == ei) {
          alreadyCovered = true;
          break;
        }
      }
      if (!alreadyCovered) {
        TraversalStep step;
        step.edgeIdx = static_cast<uint32_t>(ei);
        step.srcNodePos = static_cast<uint32_t>(relsInfo[ei].srcNodeIdx);
        step.dstNodePos = static_cast<uint32_t>(relsInfo[ei].dstNodeIdx);
        steps.push_back(step);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// CompleteAnchoredMatchFromNode — all derivations containing v at nodePos
// ---------------------------------------------------------------------------

std::vector<PatternMaterializedIndex::Derivation>
PatternMaterializedIndex::CompleteAnchoredMatchFromNode(PropertyGraph& graph,
                                                        timestamp_t ts,
                                                        size_t nodePos, vid_t v,
                                                        label_t v_label,
                                                        bool applyPredicate) {
  if (nodePos >= node_labels_.size() ||
      nodePos >= node_traversal_plans_.size()) {
    return {};
  }
  const size_t numNodes = node_labels_.size();
  Derivation init;
  init.relationIdentities.resize(pattern_ir_.relsInfo.size());
  init.nodeVids.resize(numNodes, kInvalidVid);
  init.nodeLabels.resize(numNodes, std::numeric_limits<label_t>::max());
  init.nodeVids[nodePos] = v;
  init.nodeLabels[nodePos] = v_label;

  std::vector<Derivation> currentLayer = {std::move(init)};
  currentLayer = RunTraversalSteps(graph, ts, node_traversal_plans_[nodePos],
                                   std::move(currentLayer));
  deduplicateDerivations(currentLayer);
  if (applyPredicate)
    FilterDerivationsByPredicate(graph, ts, currentLayer);
  return currentLayer;
}

}  // namespace neug
