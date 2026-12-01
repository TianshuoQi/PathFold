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

namespace {


// Map batch edges to their (s, d) orientation for a hop: s is the node at
// path position j (is_outgoing ? src : dst). Sort by (s, d) for CSR locality
// of both the n:1 check and the backward prefix walk, then drop exact
// duplicates (UNWIND can emit the same edge twice). Dedup is by the (s, d)
// PAIR — never by s alone, which would hide edges of a violating source.
std::vector<std::pair<vid_t, vid_t>> NormalizeEdgeBatch(
    const std::vector<std::pair<vid_t, vid_t>>& edges, bool is_outgoing) {
  std::vector<std::pair<vid_t, vid_t>> sd;
  sd.reserve(edges.size());
  for (auto& [src, dst] : edges) {
    sd.emplace_back(is_outgoing ? src : dst, is_outgoing ? dst : src);
  }
  std::sort(sd.begin(), sd.end());
  sd.erase(std::unique(sd.begin(), sd.end()), sd.end());
  return sd;
}
}  // namespace



// ---------------------------------------------------------------------------
// MaintenanceStrategy — default txn overloads (discard txn → graph path)
// ---------------------------------------------------------------------------

void detail::MaintenanceStrategy::OnEdgeInserted(UpdateTransaction& txn,
                                                 label_t edge_label,
                                                 label_t src_label,
                                                 label_t dst_label, vid_t src,
                                                 vid_t dst) {
  // Default: delegate to the PropertyGraph virtual. Subclasses that need
  // undo-log / WAL coverage (S2) must override this.
  OnEdgeInserted(txn.graph(), txn.timestamp(), edge_label, src_label, dst_label,
                 src, dst, txn.getAllocator());
}

void detail::MaintenanceStrategy::OnEdgeDeleted(UpdateTransaction& txn,
                                                label_t edge_label,
                                                label_t src_label,
                                                label_t dst_label, vid_t src,
                                                vid_t dst) {
  OnEdgeDeleted(txn.graph(), txn.timestamp(), edge_label, src_label, dst_label,
                src, dst);
}

void detail::MaintenanceStrategy::OnVertexPropertyChanged(
    UpdateTransaction& txn, label_t vertex_label, vid_t vid, int prop_id,
    const Property& old_val, const Property& new_val) {
  OnVertexPropertyChanged(txn.graph(), txn.timestamp(), vertex_label, vid,
                          prop_id, old_val, new_val);
}

// ---------------------------------------------------------------------------
// MaintenanceStrategy — default batch implementations (delegate to per-edge)
// ---------------------------------------------------------------------------

void detail::MaintenanceStrategy::OnEdgesBatchInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges,
    Allocator& alloc) {
  for (auto& [src, dst] : edges) {
    OnEdgeInserted(graph, ts, edge_label, src_label, dst_label, src, dst,
                   alloc);
  }
}

void detail::MaintenanceStrategy::OnEdgesBatchDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  for (auto& [src, dst] : edges) {
    OnEdgeDeleted(graph, ts, edge_label, src_label, dst_label, src, dst);
  }
}

void detail::MaintenanceStrategy::OnEdgesBatchInserted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  for (auto& [src, dst] : edges) {
    OnEdgeInserted(txn, edge_label, src_label, dst_label, src, dst);
  }
}

void detail::MaintenanceStrategy::OnEdgesBatchDeleted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  for (auto& [src, dst] : edges) {
    OnEdgeDeleted(txn, edge_label, src_label, dst_label, src, dst);
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — construction (path extraction)
// ---------------------------------------------------------------------------

detail::VertexPushdownStrategy::VertexPushdownStrategy(
    const FillIndexAuxInfo& aux, const Schema& schema,
    const catalog::Catalog& catalog, transaction::Transaction* txn) {
  NEUG_ASSERT(aux.getFillType() == FillEntryType::NODE);

  const auto& pattern = aux.getPatternIR();
  const auto& nodesInfo = pattern.nodesInfo;
  const auto& relsInfo = pattern.relsInfo;

  auto anchorIt = pattern.nodeUniqNameToPos.find(aux.getTableUniqName());
  NEUG_ASSERT(anchorIt != pattern.nodeUniqNameToPos.end());
  const uint32_t anchorPos = static_cast<uint32_t>(anchorIt->second);
  NEUG_ASSERT(anchorPos < nodesInfo.size());

  // Build ordered node chain from anchor by following edges.
  std::vector<uint32_t> nodeChain;
  std::vector<uint32_t> relChain;  // rel index for each hop
  std::vector<bool> isOutgoing;    // direction for each hop

  uint32_t current = anchorPos;
  nodeChain.push_back(current);

  while (true) {
    const auto& node = nodesInfo[current];
    uint32_t nextNode = UINT32_MAX;
    uint32_t usedRel = UINT32_MAX;
    bool outgoing = true;

    for (const auto& adj : node.outgoing) {
      auto dst = adj.dstNodeIdx;
      if (std::find(nodeChain.begin(), nodeChain.end(), dst) != nodeChain.end())
        continue;
      if (nextNode != UINT32_MAX) {
        THROW_RUNTIME_ERROR(
            "Non-linear FILL pattern. Only linear chains are supported.");
      }
      nextNode = dst;
      outgoing = true;
      for (size_t ri = 0; ri < relsInfo.size(); ++ri) {
        if (relsInfo[ri].srcNodeIdx == current &&
            relsInfo[ri].dstNodeIdx == dst && !relsInfo[ri].relLabels.empty()) {
          usedRel = ri;
          break;
        }
      }
    }

    for (const auto& adj : node.incoming) {
      auto dst = adj.dstNodeIdx;
      if (std::find(nodeChain.begin(), nodeChain.end(), dst) != nodeChain.end())
        continue;
      if (nextNode != UINT32_MAX) {
        THROW_RUNTIME_ERROR(
            "Non-linear FILL pattern. Only linear chains are supported.");
      }
      nextNode = dst;
      outgoing = false;
      for (size_t ri = 0; ri < relsInfo.size(); ++ri) {
        if (relsInfo[ri].dstNodeIdx == current &&
            relsInfo[ri].srcNodeIdx == dst && !relsInfo[ri].relLabels.empty()) {
          usedRel = ri;
          break;
        }
      }
    }

    for (const auto& adj : node.undirected) {
      auto dst = adj.dstNodeIdx;
      if (std::find(nodeChain.begin(), nodeChain.end(), dst) != nodeChain.end())
        continue;
      if (nextNode != UINT32_MAX) {
        THROW_RUNTIME_ERROR(
            "Non-linear FILL pattern. Only linear chains are supported.");
      }
      nextNode = dst;
      outgoing = true;
      for (size_t ri = 0; ri < relsInfo.size(); ++ri) {
        if ((relsInfo[ri].srcNodeIdx == current &&
             relsInfo[ri].dstNodeIdx == dst) ||
            (relsInfo[ri].srcNodeIdx == dst &&
             relsInfo[ri].dstNodeIdx == current)) {
          usedRel = ri;
          break;
        }
      }
    }

    if (nextNode == UINT32_MAX)
      break;  // Reached endpoint.
    current = nextNode;
    nodeChain.push_back(current);
    relChain.push_back(usedRel);
    isOutgoing.push_back(outgoing);
  }

  // Resolve vertex labels for each node in the chain.
  // Multi-label nodes (e.g. (n:A|B)) are not supported: using only the first
  // label would silently corrupt the index for paths through the other labels.
  // Fail fast here so the caller's try/catch logs a warning and skips this
  // index.
  for (size_t i = 0; i < nodeChain.size(); ++i) {
    const auto& labels = nodesInfo[nodeChain[i]].nodeLabels;
    NEUG_ASSERT(!labels.empty());
    if (labels.size() > 1) {
      THROW_RUNTIME_ERROR(
          "Multi-label nodes (e.g. n:A|B) are not supported for incremental "
          "maintenance. Only single-label nodes are allowed in a FILL "
          "pattern.");
    }
    path_vertex_labels_.push_back(
        resolveVertexLabel(labels[0], catalog, txn, schema));
  }
  anchor_label_ = path_vertex_labels_[0];

  // Resolve FillPathHop for each edge in the chain.
  for (size_t i = 0; i < relChain.size(); ++i) {
    const auto& rel = relsInfo[relChain[i]];
    FillPathHop hop;
    hop.src_vertex_label = path_vertex_labels_[i];
    hop.dst_vertex_label = path_vertex_labels_[i + 1];
    NEUG_ASSERT(!rel.relLabels.empty());
    hop.edge_label = resolveEdgeLabel(rel.relLabels[0], catalog, txn, schema);
    hop.is_outgoing = isOutgoing[i];
    path_.push_back(hop);
    watched_edge_labels_.insert(hop.edge_label);

    const EdgeTableSubscription subscription =
        hop.is_outgoing
            ? EdgeTableSubscription{hop.edge_label, hop.src_vertex_label,
                                    hop.dst_vertex_label}
            : EdgeTableSubscription{hop.edge_label, hop.dst_vertex_label,
                                    hop.src_vertex_label};
    if (std::find(watched_edge_tables_.begin(), watched_edge_tables_.end(),
                  subscription) == watched_edge_tables_.end()) {
      watched_edge_tables_.push_back(subscription);
    }
  }

  // Resolve the NODE_PROPERTY slice only. Mixed indexes share one catalog
  // target-column vector, so copying every target here would leave the source
  // metadata vectors shorter than target_columns_ and make the point strategy
  // read aggregate-column entries out of bounds.
  const auto& colInfos = aux.getIndexColumnInfos();
  const auto& allTargetColumns = aux.getTargetColumns();
  for (size_t i = 0; i < colInfos.size(); ++i) {
    const auto& info = colInfos[i];
    if (info->columnType == IndexColumnType::NODE_PROPERTY) {
      if (i >= allTargetColumns.size() || allTargetColumns[i].empty()) {
        THROW_RUNTIME_ERROR(
            "VertexPushdownStrategy: NODE_PROPERTY has no target column");
      }
      const auto& targetColumn = allTargetColumns[i];
      target_columns_.push_back(targetColumn);
      auto* anchorSchema = schema.get_vertex_schema(anchor_label_).get();
      const int targetPropId = anchorSchema->get_property_index(targetColumn);
      if (targetPropId < 0) {
        std::ostringstream schemaState;
        for (size_t slot = 0; slot < anchorSchema->property_names.size();
             ++slot) {
          if (slot > 0)
            schemaState << ", ";
          schemaState << slot << ':' << anchorSchema->property_names[slot]
                      << (anchorSchema->vprop_soft_deleted[slot] ? "[deleted]"
                                                                 : "[active]");
        }
        THROW_RUNTIME_ERROR(
            "VertexPushdownStrategy: target property '" + targetColumn +
            "' does not exist; anchor label=" +
            std::to_string(static_cast<uint32_t>(anchor_label_)) +
            ", target table=" + aux.getTableName() +
            ", target uniq=" + aux.getTableUniqName() +
            ", anchor node=" + nodesInfo[nodeChain[0]].varName + "/" +
            nodesInfo[nodeChain[0]].uniqName + ", schema slots={" +
            schemaState.str() + "}");
      }
      target_prop_ids_.push_back(targetPropId);

      size_t pos = UINT64_MAX;
      for (size_t ni = 0; ni < nodeChain.size(); ++ni) {
        if (nodesInfo[nodeChain[ni]].uniqName == info->nodeUnique) {
          pos = ni;
          break;
        }
      }
      NEUG_ASSERT(pos != UINT64_MAX);
      source_node_positions_.push_back(pos);
      int propId = -1;
      try {
        propId = schema.get_vertex_schema(path_vertex_labels_[pos])
                     ->get_property_index(info->propertyName);
      } catch (const std::exception&) { propId = kSourcePropIsOid; }
      source_prop_ids_.push_back(propId < 0 ? kSourcePropIsOid : propId);
    }
  }
  const bool aggregatePresence =
      std::any_of(colInfos.begin(), colInfos.end(), [](const auto& info) {
        return info->columnType == IndexColumnType::NODE_AGGREGATE ||
               info->columnType == IndexColumnType::REL_AGGREGATE ||
               info->columnType ==
                   IndexColumnType::REL_COMPUATION_WITH_AGGREGATION;
      });
  if (!aggregatePresence) {
    const auto anchorSchema = schema.get_vertex_schema(anchor_label_);
    const auto& types = schema.get_vertex_properties_id(anchor_label_);
    const auto& defaults = anchorSchema->get_default_property_values();
    for (const auto& name : aux.getPresenceColumns()) {
      const int property = anchorSchema->get_property_index(name);
      if (property < 0 || types[property] != DataTypeId::kBoolean)
        THROW_RUNTIME_ERROR(
            "VertexPushdownStrategy: presence output requires BOOL storage");
      presence_prop_ids_.push_back(property);
      presence_defaults_.push_back(
          static_cast<size_t>(property) < defaults.size() &&
                  defaults[property].type() == DataTypeId::kBoolean
              ? defaults[property] : Property::from_bool(false));
    }
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — traversal helpers
// ---------------------------------------------------------------------------

std::vector<vid_t> detail::VertexPushdownStrategy::ReverseMatchPrefix(
    PropertyGraph& graph, timestamp_t ts, size_t j, vid_t s) {
  return ReverseMatchPrefix(graph, ts, j, std::vector<vid_t>{s});
}

std::vector<vid_t> detail::VertexPushdownStrategy::ReverseMatchPrefix(
    PropertyGraph& graph, timestamp_t ts, size_t j,
    const std::vector<vid_t>& src_vertices) {
  // Start with all source vertices, deduplicated via unordered_set.
  std::unordered_set<vid_t> current(src_vertices.begin(), src_vertices.end());

  for (int i = static_cast<int>(j) - 1; i >= 0; --i) {
    const auto& hop = path_[i];
    std::unordered_set<vid_t> next_set;

    for (vid_t vid : current) {
      if (hop.is_outgoing) {
        auto view = graph.GetGenericIncomingGraphView(
            hop.dst_vertex_label, hop.src_vertex_label, hop.edge_label, ts);
        for (auto it = view.get_edges(vid).begin();
             it != view.get_edges(vid).end(); ++it) {
          next_set.insert(it.get_vertex());
        }
      } else {
        auto view = graph.GetGenericOutgoingGraphView(
            hop.dst_vertex_label, hop.src_vertex_label, hop.edge_label, ts);
        for (auto it = view.get_edges(vid).begin();
             it != view.get_edges(vid).end(); ++it) {
          next_set.insert(it.get_vertex());
        }
      }
    }
    current = std::move(next_set);
    if (current.empty())
      return {};
  }
  return std::vector<vid_t>(current.begin(), current.end());
}

std::vector<std::vector<vid_t>>
detail::VertexPushdownStrategy::ReverseMatchPrefixPartitioned(
    PropertyGraph& graph, timestamp_t ts, size_t j,
    const std::vector<vid_t>& src_vertices) {
  // Precondition: src_vertices sorted ascending, duplicates removed.
  NEUG_ASSERT(src_vertices.size() <=
              static_cast<size_t>(std::numeric_limits<uint32_t>::max()));
  const uint32_t num_srcs = static_cast<uint32_t>(src_vertices.size());
  std::vector<std::vector<vid_t>> result(num_srcs);
  if (num_srcs == 0)
    return result;

  // Current level: (vid at path position i+1) → source index. The vector
  // gives deterministic processing order; the map is only a dedup index.
  std::vector<std::pair<vid_t, uint32_t>> current;
  current.reserve(num_srcs);
  for (uint32_t idx = 0; idx < num_srcs; ++idx) {
    current.emplace_back(src_vertices[idx], idx);
  }

  for (int i = static_cast<int>(j) - 1; i >= 0; --i) {
    const auto& hop = path_[i];
    std::unordered_map<vid_t, uint32_t> next_index;  // vid → position in next
    std::vector<std::pair<vid_t, uint32_t>> next;

    auto add_neighbor = [&](vid_t n, uint32_t src_idx) {
      auto [it, inserted] =
          next_index.try_emplace(n, static_cast<uint32_t>(next.size()));
      if (inserted) {
        next.emplace_back(n, src_idx);
      } else if (next[it->second].second != src_idx) {
        // Prefix FD violated: two distinct sources reach the same node at
        // this level. Keep the smaller source index (deterministic,
        // independent of traversal order) and warn once per conflict.
        LOG(WARNING) << "FILL index prefix FD conflict at hop " << i
                     << ": vertex " << n << " reachable from sources "
                     << src_vertices[next[it->second].second] << " and "
                     << src_vertices[src_idx] << "; keeping the smaller one.";
        if (src_idx < next[it->second].second) {
          next[it->second].second = src_idx;
        }
      }
    };

    if (hop.is_outgoing) {
      auto view = graph.GetGenericIncomingGraphView(
          hop.dst_vertex_label, hop.src_vertex_label, hop.edge_label, ts);
      for (auto& [vid, src_idx] : current) {
        for (auto it = view.get_edges(vid).begin();
             it != view.get_edges(vid).end(); ++it) {
          add_neighbor(it.get_vertex(), src_idx);
        }
      }
    } else {
      auto view = graph.GetGenericOutgoingGraphView(
          hop.dst_vertex_label, hop.src_vertex_label, hop.edge_label, ts);
      for (auto& [vid, src_idx] : current) {
        for (auto it = view.get_edges(vid).begin();
             it != view.get_edges(vid).end(); ++it) {
          add_neighbor(it.get_vertex(), src_idx);
        }
      }
    }
    current = std::move(next);
    if (current.empty())
      return result;  // no source reaches any anchor
  }

  // Emit per-source anchor lists (j == 0: each source is its own anchor).
  for (auto& [vid, src_idx] : current)
    result[src_idx].push_back(vid);
  return result;
}

std::optional<std::vector<vid_t>>
detail::VertexPushdownStrategy::ForwardMatchSuffix(PropertyGraph& graph,
                                                   timestamp_t ts, size_t j,
                                                   vid_t d) {
  vid_t current = d;
  std::vector<vid_t> suffix;
  suffix.push_back(current);

  for (size_t i = j + 1; i < path_.size(); ++i) {
    const auto& hop = path_[i];
    if (hop.is_outgoing) {
      // Storage edge: src → dst. current has label src_vertex_label.
      auto view = graph.GetGenericOutgoingGraphView(
          hop.src_vertex_label, hop.dst_vertex_label, hop.edge_label, ts);
      auto edges = view.get_edges(current);
      auto it = edges.begin();
      if (it == edges.end())
        return std::nullopt;
      current = it.get_vertex();
    } else {
      // Storage edge: (dst_vertex_label)→(src_vertex_label).
      // current has label src_vertex_label (= storage dst).
      // We traverse the incoming CSR to find storage-src nodes
      // (dst_vertex_label). GetGenericIncomingGraphView(A, B): query vertex
      // label A, get nbrs B.
      auto view = graph.GetGenericIncomingGraphView(
          hop.src_vertex_label, hop.dst_vertex_label, hop.edge_label, ts);
      auto edges = view.get_edges(current);
      auto it = edges.begin();
      if (it == edges.end())
        return std::nullopt;
      current = it.get_vertex();
    }
    suffix.push_back(current);
  }
  return suffix;
}

vid_t detail::VertexPushdownStrategy::WalkForwardToPosition(
    PropertyGraph& graph, timestamp_t ts, vid_t start, size_t from_pos,
    size_t to_pos) {
  vid_t current = start;
  for (size_t i = from_pos; i < to_pos; ++i) {
    const auto& hop = path_[i];
    if (hop.is_outgoing) {
      auto view = graph.GetGenericOutgoingGraphView(
          hop.src_vertex_label, hop.dst_vertex_label, hop.edge_label, ts);
      auto edges = view.get_edges(current);
      auto it = edges.begin();
      if (it == edges.end())
        return static_cast<vid_t>(UINT64_MAX);
      current = it.get_vertex();
    } else {
      auto view = graph.GetGenericIncomingGraphView(
          hop.src_vertex_label, hop.dst_vertex_label, hop.edge_label, ts);
      auto edges = view.get_edges(current);
      auto it = edges.begin();
      if (it == edges.end())
        return static_cast<vid_t>(UINT64_MAX);
      current = it.get_vertex();
    }
  }
  return current;
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — ApplyUpdates
// ---------------------------------------------------------------------------

std::vector<std::vector<std::pair<int, Property>>>
detail::VertexPushdownStrategy::ComputeAnchorUpdates(
    PropertyGraph& graph, timestamp_t ts, const std::vector<vid_t>& anchors,
    const std::optional<std::vector<vid_t>>& suffix, size_t j, vid_t s_at_j) {
  std::vector<std::vector<std::pair<int, Property>>> out(anchors.size());
  for (auto& values : out) {
    for (size_t i = 0; i < presence_prop_ids_.size(); ++i) {
      values.emplace_back(presence_prop_ids_[i], suffix.has_value()
          ? Property::from_bool(true) : presence_defaults_[i]);
    }
  }

  // Helper: read a property from a source vertex.
  auto read_prop = [&](vid_t srcVid, size_t ci) -> Property {
    int srcPropId = source_prop_ids_[ci];
    label_t srcLabel = path_vertex_labels_[source_node_positions_[ci]];
    if (srcPropId == kSourcePropIsOid) {
      return graph.GetOid(srcLabel, srcVid, ts);
    }
    auto col = graph.GetVertexPropertyColumn(srcLabel, srcPropId);
    return col ? col->get_prop(srcVid) : Property();
  };

  if (!suffix.has_value()) {
    // DELETE path (or n:1 violation): nullify ALL columns. Emit an empty
    // Property marker per column; the write phase resolves the type-safe
    // zero value via get_default_value().
    for (size_t a = 0; a < anchors.size(); ++a) {
      auto& vals = out[a];
      vals.reserve(target_columns_.size());
      for (size_t ci = 0; ci < target_columns_.size(); ++ci) {
        vals.emplace_back(target_prop_ids_[ci], Property());
      }
    }
    return out;
  }

  // INSERT path: fill ALL columns correctly (S4 fix).
  // For each column, the source node position (srcPos) determines which node
  // to read the property from:
  //   srcPos > j  → node is in the suffix chain
  //   srcPos == j → node is s_at_j (the changed edge's path-src)
  //   srcPos < j  → node is in the prefix; find it by walking forward from the
  //   anchor srcPos == 0 → anchor itself

  // Separate columns into categories.
  struct SuffixCol {
    size_t ci;
    size_t suffixIdx;
  };
  struct AtJCol {
    size_t ci;
  };
  struct PrefixCol {
    size_t ci;
    size_t srcPos;
  };

  std::vector<SuffixCol> suffix_cols;
  std::vector<AtJCol> at_j_cols;
  std::vector<PrefixCol> prefix_cols;

  for (size_t ci = 0; ci < target_columns_.size(); ++ci) {
    size_t srcPos = source_node_positions_[ci];
    if (srcPos > j) {
      size_t suffixIdx = srcPos - (j + 1);
      if (suffixIdx < suffix->size()) {
        suffix_cols.push_back({ci, suffixIdx});
      } else {
        // Broken suffix — nullify this column (empty marker).
        for (size_t a = 0; a < anchors.size(); ++a) {
          out[a].emplace_back(target_prop_ids_[ci], Property());
        }
      }
    } else if (srcPos == j && s_at_j != static_cast<vid_t>(-1)) {
      at_j_cols.push_back({ci});
    } else if (srcPos == 0) {
      // Anchor itself is the source — handle per-anchor below.
      prefix_cols.push_back({ci, 0});
    } else {
      // srcPos > 0 and srcPos < j: need per-anchor forward walk.
      prefix_cols.push_back({ci, srcPos});
    }
  }

  // Apply suffix-sourced columns (same value for all anchors).
  for (auto& sc : suffix_cols) {
    vid_t srcVid = (*suffix)[sc.suffixIdx];
    Property val = read_prop(srcVid, sc.ci);
    for (size_t a = 0; a < anchors.size(); ++a) {
      out[a].emplace_back(target_prop_ids_[sc.ci], val);
    }
  }

  // Apply j-sourced columns (same value for all anchors).
  for (auto& ac : at_j_cols) {
    Property val = read_prop(s_at_j, ac.ci);
    for (size_t a = 0; a < anchors.size(); ++a) {
      out[a].emplace_back(target_prop_ids_[ac.ci], val);
    }
  }

  // Apply prefix-sourced columns (per-anchor, requires forward walk).
  if (!prefix_cols.empty()) {
    for (size_t a = 0; a < anchors.size(); ++a) {
      vid_t anchor = anchors[a];
      for (auto& pc : prefix_cols) {
        Property val;
        if (pc.srcPos == 0) {
          val = read_prop(anchor, pc.ci);
        } else {
          vid_t midNode =
              WalkForwardToPosition(graph, ts, anchor, 0, pc.srcPos);
          if (midNode != static_cast<vid_t>(UINT64_MAX)) {
            val = read_prop(midNode, pc.ci);
          }
          // else: path broken → empty marker → nullify at write time
        }
        out[a].emplace_back(target_prop_ids_[pc.ci], val);
      }
    }
  }
  return out;
}

void detail::VertexPushdownStrategy::WriteAnchorUpdates(
    PropertyGraph& graph, timestamp_t ts, vid_t anchor,
    const std::vector<std::pair<int, Property>>& vals, UpdateTransaction* txn) {
  // write_prop: routes the property write through the txn (undo-log + WAL)
  // when on the server path, or directly to the graph on the embedded ts=0
  // path (S2).
  auto write_prop = [&](int anchorPropId, const Property& val) {
    if (txn) {
      txn->UpdateVertexProperty(anchor_label_, anchor, anchorPropId, val);
    } else {
      graph.UpdateVertexProperty(anchor_label_, anchor, anchorPropId, val, ts);
    }
  };

  for (auto& [propId, val] : vals) {
    if (val.type() == DataTypeId::kEmpty) {
      // Nullify: type-safe zero value matching the column's DataTypeId.
      auto col = graph.GetVertexPropertyColumn(anchor_label_, propId);
      write_prop(propId,
                 get_default_value(col ? col->type() : DataTypeId::kEmpty));
    } else {
      write_prop(propId, val);
    }
  }
}

void detail::VertexPushdownStrategy::ApplyUpdates(
    PropertyGraph& graph, timestamp_t ts, const std::vector<vid_t>& anchors,
    const std::optional<std::vector<vid_t>>& suffix, size_t j, vid_t s_at_j,
    UpdateTransaction* txn) {
  auto computed = ComputeAnchorUpdates(graph, ts, anchors, suffix, j, s_at_j);
  for (size_t a = 0; a < anchors.size(); ++a) {
    WriteAnchorUpdates(graph, ts, anchors[a], computed[a], txn);
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — batch insert core (per-source partitioning)
// ---------------------------------------------------------------------------

void detail::VertexPushdownStrategy::ApplyBatchInsertAtHop(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label,
    const std::vector<std::pair<vid_t, vid_t>>& sorted_sd, size_t j,
    UpdateTransaction* txn) {
  if (sorted_sd.empty())
    return;
  if (sorted_sd.size() < kBatchParallelThreshold) {
    ApplyBatchInsertAtHopSerial(graph, ts, edge_label, sorted_sd, j, txn);
  } else {
    ApplyBatchInsertAtHopParallel(graph, ts, edge_label, sorted_sd, j, txn);
  }
}

void detail::VertexPushdownStrategy::ApplyBatchInsertAtHopSerial(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label,
    const std::vector<std::pair<vid_t, vid_t>>& sorted_sd, size_t j,
    UpdateTransaction* txn) {
  if (sorted_sd.empty())
    return;

  // Unique sources, in sorted order (sorted_sd is sorted by s).
  std::vector<vid_t> unique_srcs;
  unique_srcs.reserve(sorted_sd.size());
  for (auto& [s, d] : sorted_sd) {
    if (unique_srcs.empty() || unique_srcs.back() != s)
      unique_srcs.push_back(s);
  }

  // Provenance-aware backward walk: anchor sets of distinct sources are
  // disjoint under the n:1 FD, so updates can be applied per source without
  // cross-talk between batch edges.
  auto anchors_per_src =
      ReverseMatchPrefixPartitioned(graph, ts, j, unique_srcs);
  bool any = false;
  for (auto& v : anchors_per_src) {
    if (!v.empty()) {
      any = true;
      break;
    }
  }
  if (!any)
    return;

  // n:1 check per unique source (outgoing hops only, same as the single-edge
  // path). Early exit once a second outgoing edge is found.
  std::unordered_set<vid_t> n1_violations;
  if (path_[j].is_outgoing) {
    auto check_view = graph.GetGenericOutgoingGraphView(
        path_[j].src_vertex_label, path_[j].dst_vertex_label,
        path_[j].edge_label, ts);
    for (vid_t s : unique_srcs) {
      int cnt = 0;
      for (auto it = check_view.get_edges(s).begin();
           it != check_view.get_edges(s).end(); ++it) {
        if (++cnt > 1) {
          n1_violations.insert(s);
          break;
        }
      }
    }
  }

  // Per-source runs over sorted_sd. After pair-dedup, a run contains >1 edge
  // only when the graph count for s exceeds 1 (violation); the per-run loop
  // handles both cases uniformly.
  size_t src_idx = 0, i = 0;
  while (i < sorted_sd.size()) {
    vid_t s = sorted_sd[i].first;
    size_t run_end = i;
    while (run_end < sorted_sd.size() && sorted_sd[run_end].first == s) {
      ++run_end;
    }
    const auto& my_anchors = anchors_per_src[src_idx++];

    if (n1_violations.count(s)) {
      LOG(WARNING) << "FILL index n:1 violation at hop " << j
                   << " (edge_label=" << edge_label << ", src_vid=" << s
                   << "): nullifying this source's anchors only.";
      if (!my_anchors.empty()) {
        ApplyUpdates(graph, ts, my_anchors, std::nullopt, j,
                     static_cast<vid_t>(-1), txn);
      }
    } else {
      for (size_t k = i; k < run_end; ++k) {
        vid_t d = sorted_sd[k].second;
        auto suffix = ForwardMatchSuffix(graph, ts, j, d);
        // suffix == nullopt → ApplyUpdates nullifies my_anchors' columns.
        ApplyUpdates(graph, ts, my_anchors, suffix, j, s, txn);
      }
    }
    i = run_end;
  }
}

void detail::VertexPushdownStrategy::ApplyBatchInsertAtHopParallel(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label,
    const std::vector<std::pair<vid_t, vid_t>>& sorted_sd, size_t j,
    UpdateTransaction* txn) {
  // Split the source runs evenly across workers.
  struct Run {
    vid_t s;
    size_t begin;
    size_t end;
  };
  std::vector<Run> runs;
  runs.reserve(sorted_sd.size());
  size_t i = 0;
  while (i < sorted_sd.size()) {
    vid_t s = sorted_sd[i].first;
    size_t run_end = i;
    while (run_end < sorted_sd.size() && sorted_sd[run_end].first == s) {
      ++run_end;
    }
    runs.push_back({s, i, run_end});
    i = run_end;
  }

  const size_t num_runs = runs.size();
  auto num_threads = std::min<size_t>(
      MaintenancePoolThreads(),
      (num_runs + kBatchMinEdgesPerThread - 1) / kBatchMinEdgesPerThread);
  if (num_threads < 1)
    num_threads = 1;

  // Per-worker output: (anchor, per-column values) pairs in run order.
  using AnchorVals =
      std::vector<std::pair<vid_t, std::vector<std::pair<int, Property>>>>;
  std::vector<AnchorVals> worker_out(num_threads);

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  // Compute phase (parallel, read-only graph access): per-source backward
  // walk, n:1 check, forward suffix walk and per-anchor value computation.
  // Concurrent reads on the same PropertyGraph are the accepted pattern from
  // the aggregate maintainer's parallel path.
  for (size_t w = 0; w < num_threads; ++w) {
    const size_t begin = num_runs * w / num_threads;
    const size_t end = num_runs * (w + 1) / num_threads;
    workers.emplace_back([&, w, begin, end]() {
      try {
        auto& out = worker_out[w];
        for (size_t r = begin;
             r < end && !failed.load(std::memory_order_relaxed); ++r) {
          const Run& run = runs[r];
          auto anchors = ReverseMatchPrefix(graph, ts, j, run.s);
          if (anchors.empty())
            continue;

          // n:1 check (outgoing hops only, same as the serial path).
          bool violation = false;
          if (path_[j].is_outgoing) {
            auto check_view = graph.GetGenericOutgoingGraphView(
                path_[j].src_vertex_label, path_[j].dst_vertex_label,
                path_[j].edge_label, ts);
            int cnt = 0;
            for (auto it = check_view.get_edges(run.s).begin();
                 it != check_view.get_edges(run.s).end(); ++it) {
              if (++cnt > 1) {
                violation = true;
                break;
              }
            }
          }

          if (violation) {
            LOG(WARNING) << "FILL index n:1 violation at hop " << j
                         << " (edge_label=" << edge_label
                         << ", src_vid=" << run.s
                         << "): nullifying this source's anchors only.";
            auto computed = ComputeAnchorUpdates(
                graph, ts, anchors, std::nullopt, j, static_cast<vid_t>(-1));
            for (size_t a = 0; a < anchors.size(); ++a) {
              out.emplace_back(anchors[a], std::move(computed[a]));
            }
            continue;
          }

          for (size_t k = run.begin; k < run.end; ++k) {
            vid_t d = sorted_sd[k].second;
            auto suffix = ForwardMatchSuffix(graph, ts, j, d);
            auto computed =
                ComputeAnchorUpdates(graph, ts, anchors, suffix, j, run.s);
            for (size_t a = 0; a < anchors.size(); ++a) {
              out.emplace_back(anchors[a], std::move(computed[a]));
            }
          }
        }
      } catch (const std::exception& e) {
        failed.store(true, std::memory_order_relaxed);
        std::lock_guard<std::mutex> guard(error_mutex);
        if (first_error.empty()) {
          first_error = e.what();
        }
      }
    });
  }

  for (auto& w : workers) {
    w.join();
  }
  if (failed.load(std::memory_order_relaxed)) {
    throw std::runtime_error("ApplyBatchInsertAtHopParallel: worker failed: " +
                             first_error);
  }

  // Apply phase (serial): concatenate worker outputs in order and write.
  // Under the n:1 FD anchors are disjoint across runs; a duplicate means a
  // prefix FD violation — warn and let the later value win.
  std::unordered_set<vid_t> seen;
  seen.reserve(sorted_sd.size());
  for (auto& out : worker_out) {
    for (auto& [anchor, vals] : out) {
      if (!seen.insert(anchor).second) {
        LOG(WARNING) << "ApplyBatchInsertAtHopParallel: anchor " << anchor
                     << " produced by multiple sources (prefix FD "
                        "violation); last value wins.";
      }
      WriteAnchorUpdates(graph, ts, anchor, vals, txn);
    }
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — public interface (embedded / ts=0 path)
// ---------------------------------------------------------------------------

void detail::VertexPushdownStrategy::OnEdgeInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, vid_t src, vid_t dst, Allocator& alloc) {
  (void) src_label;
  (void) dst_label;
  (void) alloc;
  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    vid_t s = path_[j].is_outgoing ? src : dst;
    vid_t d = path_[j].is_outgoing ? dst : src;

    auto anchors = ReverseMatchPrefix(graph, ts, j, s);
    if (anchors.empty())
      continue;

    // n:1 functional-dependency check (outgoing hops only).
    // If the changed edge's source already has more than one outgoing edge for
    // this label, the FD is violated; the index value would be
    // non-deterministic. Nullify and warn rather than silently writing a wrong
    // value.
    if (path_[j].is_outgoing) {
      auto check_view = graph.GetGenericOutgoingGraphView(
          path_[j].src_vertex_label, path_[j].dst_vertex_label,
          path_[j].edge_label, ts);
      int cnt = 0;
      for (auto it = check_view.get_edges(s).begin();
           it != check_view.get_edges(s).end(); ++it) {
        ++cnt;
      }
      if (cnt > 1) {
        LOG(WARNING) << "FILL index n:1 violation at hop " << j
                     << " (edge_label=" << edge_label << ", src_vid=" << s
                     << "): found " << cnt
                     << " outgoing edges; expected at most 1. "
                        "Nullifying index to avoid silent corruption.";
        ApplyUpdates(graph, ts, anchors, std::nullopt, j);
        continue;
      }
    }

    auto suffix = ForwardMatchSuffix(graph, ts, j, d);
    ApplyUpdates(graph, ts, anchors, suffix, j, s);
  }
}

void detail::VertexPushdownStrategy::OnEdgeDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, vid_t src, vid_t dst) {
  (void) src_label;
  (void) dst_label;
  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    vid_t s = path_[j].is_outgoing ? src : dst;
    auto anchors = ReverseMatchPrefix(graph, ts, j, s);
    if (anchors.empty())
      continue;

    ApplyUpdates(graph, ts, anchors, std::nullopt, j);
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — server (MVCC) overrides (S2)
// ---------------------------------------------------------------------------

void detail::VertexPushdownStrategy::OnEdgeInserted(UpdateTransaction& txn,
                                                    label_t edge_label,
                                                    label_t src_label,
                                                    label_t dst_label,
                                                    vid_t src, vid_t dst) {
  (void) src_label;
  (void) dst_label;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    vid_t s = path_[j].is_outgoing ? src : dst;
    vid_t d = path_[j].is_outgoing ? dst : src;

    auto anchors = ReverseMatchPrefix(graph, ts, j, s);
    if (anchors.empty())
      continue;

    // n:1 check (same as embedded path).
    if (path_[j].is_outgoing) {
      auto check_view = graph.GetGenericOutgoingGraphView(
          path_[j].src_vertex_label, path_[j].dst_vertex_label,
          path_[j].edge_label, ts);
      int cnt = 0;
      for (auto it = check_view.get_edges(s).begin();
           it != check_view.get_edges(s).end(); ++it) {
        ++cnt;
      }
      if (cnt > 1) {
        LOG(WARNING) << "FILL index n:1 violation at hop " << j
                     << " (server path, edge_label=" << edge_label
                     << ", src_vid=" << s << "): " << cnt
                     << " outgoing edges. Nullifying.";
        ApplyUpdates(graph, ts, anchors, std::nullopt, j,
                     static_cast<vid_t>(-1), &txn);
        continue;
      }
    }

    auto suffix = ForwardMatchSuffix(graph, ts, j, d);
    // txn != nullptr → writes routed through txn.UpdateVertexProperty (undo-log
    // + WAL).
    ApplyUpdates(graph, ts, anchors, suffix, j, s, &txn);
  }
}

void detail::VertexPushdownStrategy::OnEdgeDeleted(UpdateTransaction& txn,
                                                   label_t edge_label,
                                                   label_t src_label,
                                                   label_t dst_label, vid_t src,
                                                   vid_t dst) {
  (void) src_label;
  (void) dst_label;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    vid_t s = path_[j].is_outgoing ? src : dst;
    auto anchors = ReverseMatchPrefix(graph, ts, j, s);
    if (anchors.empty())
      continue;

    // txn != nullptr → nullify writes go through undo-log (S2).
    ApplyUpdates(graph, ts, anchors, std::nullopt, j, static_cast<vid_t>(-1),
                 &txn);
  }
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — vertex property change propagation (Issue 8)
// ---------------------------------------------------------------------------

std::vector<std::pair<label_t, int>>
detail::VertexPushdownStrategy::watched_vertex_properties() const {
  std::vector<std::pair<label_t, int>> result;
  for (size_t ci = 0; ci < source_node_positions_.size(); ++ci) {
    int srcPropId = source_prop_ids_[ci];
    if (srcPropId < 0)
      continue;  // kSourcePropIsOid — OID never changes
    label_t srcLabel = path_vertex_labels_[source_node_positions_[ci]];
    result.emplace_back(srcLabel, srcPropId);
  }
  return result;
}

void detail::VertexPushdownStrategy::PropagateVertexPropertyChange(
    PropertyGraph& graph, timestamp_t ts, label_t vertex_label, vid_t vid,
    int prop_id, const Property& new_val, UpdateTransaction* txn) {
  for (size_t ci = 0; ci < target_columns_.size(); ++ci) {
    const auto position = source_node_positions_[ci];
    if (path_vertex_labels_[position] != vertex_label ||
        source_prop_ids_[ci] != prop_id || prop_id < 0) continue;
    auto anchors = ReverseMatchPrefix(graph, ts, position, vid);
    std::sort(anchors.begin(), anchors.end());
    anchors.erase(std::unique(anchors.begin(), anchors.end()), anchors.end());
    for (auto anchor : anchors) {
      if (WalkForwardToPosition(graph, ts, anchor, 0, path_.size()) ==
          static_cast<vid_t>(UINT64_MAX)) continue;
      if (txn) {
        if (!txn->UpdateVertexProperty(anchor_label_, anchor,
                                       target_prop_ids_[ci], new_val))
          THROW_RUNTIME_ERROR("Transactional property pushdown failed");
      } else {
        graph.UpdateVertexProperty(anchor_label_, anchor,
                                    target_prop_ids_[ci], new_val, ts);
      }
    }
  }
}

void detail::VertexPushdownStrategy::OnVertexPropertyChanged(
    PropertyGraph& graph, timestamp_t ts, label_t vertex_label, vid_t vid,
    int prop_id, const Property&, const Property& new_val) {
  PropagateVertexPropertyChange(graph, ts, vertex_label, vid, prop_id, new_val, nullptr);
}

void detail::VertexPushdownStrategy::OnVertexPropertyChanged(
    UpdateTransaction& txn, label_t vertex_label, vid_t vid, int prop_id,
    const Property&, const Property& new_val) {
  PropagateVertexPropertyChange(txn.graph(), txn.timestamp(), vertex_label,
                                vid, prop_id, new_val, &txn);
}

// ---------------------------------------------------------------------------
// VertexPushdownStrategy — batch implementations (delegate to per-edge)
// ---------------------------------------------------------------------------

void detail::VertexPushdownStrategy::OnEdgesBatchInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges,
    Allocator& alloc) {
  (void) src_label;
  (void) dst_label;
  (void) alloc;
  if (edges.empty())
    return;

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;
    auto sd = NormalizeEdgeBatch(edges, path_[j].is_outgoing);
    ApplyBatchInsertAtHop(graph, ts, edge_label, sd, j, /*txn=*/nullptr);
  }
}

void detail::VertexPushdownStrategy::OnEdgesBatchDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  (void) dst_label;
  if (edges.empty())
    return;

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    // Collect all source vertices at this hop position.
    std::vector<vid_t> src_vertices;
    src_vertices.reserve(edges.size());
    for (auto& [src, dst] : edges) {
      src_vertices.push_back(path_[j].is_outgoing ? src : dst);
    }

    // Single batch backward walk: anchors are deduplicated internally.
    auto anchors = ReverseMatchPrefix(graph, ts, j, src_vertices);
    if (anchors.empty())
      continue;

    // Nullify once — each anchor gets nullified exactly once.
    ApplyUpdates(graph, ts, anchors, std::nullopt, j);
  }
}

void detail::VertexPushdownStrategy::OnEdgesBatchInserted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  (void) dst_label;
  if (edges.empty())
    return;

  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;
    auto sd = NormalizeEdgeBatch(edges, path_[j].is_outgoing);
    ApplyBatchInsertAtHop(graph, ts, edge_label, sd, j, /*txn=*/&txn);
  }
}

void detail::VertexPushdownStrategy::OnEdgesBatchDeleted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  (void) dst_label;
  if (edges.empty())
    return;

  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  for (size_t j = 0; j < path_.size(); ++j) {
    if (path_[j].edge_label != edge_label)
      continue;

    std::vector<vid_t> src_vertices;
    src_vertices.reserve(edges.size());
    for (auto& [src, dst] : edges) {
      src_vertices.push_back(path_[j].is_outgoing ? src : dst);
    }

    auto anchors = ReverseMatchPrefix(graph, ts, j, src_vertices);
    if (anchors.empty())
      continue;

    // Nullify once per unique anchor.
    ApplyUpdates(graph, ts, anchors, std::nullopt, j, static_cast<vid_t>(-1),
                 &txn);
  }
}

}  // namespace neug
