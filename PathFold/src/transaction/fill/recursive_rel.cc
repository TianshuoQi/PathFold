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


// ---------------------------------------------------------------------------
// VariadicRelStrategy — construction
// ---------------------------------------------------------------------------

detail::VariadicRelStrategy::VariadicRelStrategy(
    const catalog::FillIndexAuxInfo& aux, const Schema& schema,
    const catalog::Catalog& catalog, transaction::Transaction* txn,
    FillIndexMaintenanceRegistry* fill_registry)
    : fill_registry_(fill_registry) {
  if (!aux.isVariadicRelIndex())
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: pattern is not a single recursive REL");

  const auto& pir = aux.getPatternIR();
  if (pir.nodesInfo.empty())
    THROW_RUNTIME_ERROR("VariadicRelStrategy: empty PatternIR");

  if (pir.relsInfo.size() != 1)
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: expected exactly 1 rel in pattern");
  const auto& rel = pir.relsInfo[0];

  if (rel.relType == common::QueryRelType::NON_RECURSIVE)
    THROW_RUNTIME_ERROR("VariadicRelStrategy: rel is not variable-length");
  if (rel.relLabels.empty())
    THROW_RUNTIME_ERROR("VariadicRelStrategy: no base edge labels");

  // Resolve base edge (e.g. REPLYOF) group label.
  base_edge_label_ = resolveEdgeLabel(rel.relLabels[0], catalog, txn, schema);
  watched_edge_labels_.insert(base_edge_label_);

  // Resolve materialized edge (e.g. ROOT_POST) group label from tableName.
  mat_edge_label_ = schema.get_edge_label_id(aux.getTableName());

  // Set depth bounds.
  lower_ = aux.getRecursiveRelLowerBound();
  upper_ = aux.getRecursiveRelUpperBound();

  // Discover base-edge sub-tables to identify comment_label_ and root_label_.
  // REPLYOF sub-tables have a consistent src label (= comment_label_) and dst
  // labels that can be the same (comment→comment) or different (comment→post).
  bool found_comment = false;
  bool found_root = false;
  label_t candidate_comment = static_cast<label_t>(-1);
  label_t candidate_root = static_cast<label_t>(-1);

  for (const auto& [key, schema_ptr] : schema.get_all_edge_schemas()) {
    (void) schema_ptr;
    auto [s, d, e] = schema.parse_edge_label(key);
    if (e != base_edge_label_)
      continue;
    const EdgeTableSubscription subscription{e, s, d};
    if (std::find(watched_edge_tables_.begin(), watched_edge_tables_.end(),
                  subscription) == watched_edge_tables_.end()) {
      watched_edge_tables_.push_back(subscription);
    }
    // Record src label (should be consistent across all base-edge sub-tables).
    if (!found_comment) {
      candidate_comment = s;
      found_comment = true;
    } else {
      if (candidate_comment != s)
        THROW_RUNTIME_ERROR(
            "VariadicRelStrategy: base edge sub-tables have "
            "inconsistent src labels — only single-src-label base edges are "
            "supported");
    }
    if (d == s) {
      reply_has_comment_parent_ = true;
    } else {
      if (!found_root) {
        candidate_root = d;
        found_root = true;
      } else {
        if (candidate_root != d)
          THROW_RUNTIME_ERROR(
              "VariadicRelStrategy: base edge has multiple distinct "
              "non-self dst labels — ambiguous root label");
      }
      reply_has_post_parent_ = true;
    }
  }

  if (!found_comment)
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: no sub-tables found for base edge");
  if (!reply_has_post_parent_)
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: base edge has no comment->root "
        "sub-table; cannot determine root label");

  comment_label_ = candidate_comment;
  root_label_ = candidate_root;

  // Pattern endpoints describe the recursive traversal; RETURN endpoints
  // determine the physical direction of the materialized table. They need
  // not have the same order (a reverse root lookup is equally valid).
  auto sourcePos = rel.srcNodeIdx;
  auto targetPos = rel.dstNodeIdx;
  if (rel.edgeType == common::EdgeType::INCOMING)
    std::swap(sourcePos, targetPos);
  if (rel.edgeType == common::EdgeType::UNDIRECTED ||
      sourcePos >= pir.nodesInfo.size() || targetPos >= pir.nodesInfo.size())
    THROW_RUNTIME_ERROR("VariadicRelStrategy: expected directed endpoints");
  const auto& sourceNode = pir.nodesInfo[sourcePos];
  const auto& targetNode = pir.nodesInfo[targetPos];
  const auto& outputSource = aux.getSrcNodeUniqueName();
  const auto& outputTarget = aux.getDstNodeUniqueName();
  const bool forwardTable =
      schema.has_edge_label(comment_label_, root_label_, mat_edge_label_);
  const bool reverseTable =
      schema.has_edge_label(root_label_, comment_label_, mat_edge_label_);
  if (!outputSource.empty() && !outputTarget.empty()) {
    if (outputSource == sourceNode.uniqName &&
        outputTarget == targetNode.uniqName) {
      reversed_output_ = false;
    } else if (outputSource == targetNode.uniqName &&
               outputTarget == sourceNode.uniqName) {
      reversed_output_ = true;
    } else {
      THROW_RUNTIME_ERROR(
          "VariadicRelStrategy: RETURN endpoints do not identify the path");
    }
  } else {
    // Old catalogs may omit endpoint identities. A single actual physical
    // orientation is unambiguous; two orientations require the stored proof.
    if (forwardTable && reverseTable)
      THROW_RUNTIME_ERROR(
          "VariadicRelStrategy: missing RETURN endpoint identities");
    reversed_output_ = reverseTable;
  }
  has_nonzero_output_ = reversed_output_ ? reverseTable : forwardTable;

  const auto sourceLabels =
      resolveAllNodeLabels(sourceNode, catalog, txn, schema);
  const auto targetLabels =
      resolveAllNodeLabels(targetNode, catalog, txn, schema);
  const bool hasZeroOutput = lower_ == 0 &&
      schema.has_edge_label(root_label_, root_label_, mat_edge_label_) &&
      std::find(sourceLabels.begin(), sourceLabels.end(), root_label_) !=
          sourceLabels.end() &&
      std::find(targetLabels.begin(), targetLabels.end(), root_label_) !=
          targetLabels.end();
  if (!has_nonzero_output_ && !hasZeroOutput)
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: materialized edge table has no compatible "
        "recursive output partition");
  if (!has_nonzero_output_) {
    // This typed branch contains only (root, root) identities. Source edge
    // writes cannot affect it; PatternMaterializedIndex handles root vertex
    // insertion/deletion independently. A tombstone bitmap's unused slot is
    // not evidence that a child/root physical table exists.
    watched_edge_labels_.clear();
    watched_edge_tables_.clear();
  }
}

std::string detail::VariadicRelStrategy::ReplyTreeShapeError(
    const catalog::FillIndexAuxInfo& aux, const Schema& schema,
    const catalog::Catalog& catalog, transaction::Transaction* txn) {
  const auto& pir = aux.getPatternIR();
  if (pir.relsInfo.size() != 1 || pir.relsInfo[0].relLabels.empty())
    return "not a single recursive relationship";
  const auto base =
      resolveEdgeLabel(pir.relsInfo[0].relLabels[0], catalog, txn, schema);
  std::optional<label_t> child, root;
  for (const auto& [key, edgeSchema] : schema.get_all_edge_schemas()) {
    (void) edgeSchema;
    auto [s, d, e] = schema.parse_edge_label(key);
    if (e != base)
      continue;
    if (child.has_value() && *child != s)
      return "base relation leaves more than one label";
    child = s;
    if (d == s)
      continue;
    if (root.has_value() && *root != d)
      return "base relation enters more than one root label";
    root = d;
  }
  if (!child.has_value())
    return "base relation has no physical sub-table";
  if (!root.has_value())
    return "base relation has no child-to-root sub-table";
  return {};
}

// ---------------------------------------------------------------------------
// VariadicRelStrategy — traversal helpers
// ---------------------------------------------------------------------------

std::optional<std::pair<vid_t, uint32_t>>
detail::VariadicRelStrategy::ClimbToRoot(PropertyGraph& graph, timestamp_t ts,
                                         vid_t p, label_t p_label,
                                         bool allow_entry) const {
  // For an unbounded walk with lower bound at most one, only the root matters:
  // every descendant of the changed child is within the index depth range.
  // A batch insertion cannot change a parent with an existing ROOT entry
  // without giving an ancestor a second outgoing base edge, which the batch
  // uniqueness check rejects. Batch deletions read the pre-delete graph and
  // entries. Missing entries still use the base walk.
  if (allow_entry && p_label == comment_label_ && lower_ <= 1 &&
      upper_ == UINT32_MAX) {
    auto view = MaterializedRoots(graph, ts);
    auto edges = view.get_edges(p);
    VLOG(2) << "VariadicRootLookup target=" << graph.schema().get_edge_label_name(mat_edge_label_)
            << " parent=" << p << " read=entry";
    auto it = edges.begin();
    if (it != edges.end())
      return std::make_pair(it.get_vertex(), uint32_t{0});
  }
  vid_t cur = p;
  label_t cur_label = p_label;
  uint32_t depth = 0;
  // Guard against malformed (cyclic) base graphs.
  const uint32_t kGuard =
      (upper_ < UINT32_MAX - 2) ? upper_ + 2 : static_cast<uint32_t>(1u << 24);

  while (depth < kGuard) {
    if (cur_label == root_label_) {
      return std::make_pair(cur, depth);
    }
    // cur is a comment-type node; follow its unique outgoing base edge.
    // Try comment→root first (parent is a Post/root node).
    if (reply_has_post_parent_) {
      auto view = graph.GetGenericOutgoingGraphView(comment_label_, root_label_,
                                                    base_edge_label_, ts);
      VLOG(2) << "VariadicRootLookup target=" << graph.schema().get_edge_label_name(mat_edge_label_)
              << " parent=" << p << " read=base";
      auto edges = view.get_edges(cur);
      auto it = edges.begin();
      if (it != edges.end()) {
        // Parent is the root: return depth+1 for cur→root hop.
        return std::make_pair(it.get_vertex(), depth + 1);
      }
    }
    // Then comment→comment (parent is another comment-type node).
    if (reply_has_comment_parent_) {
      auto view = graph.GetGenericOutgoingGraphView(
          comment_label_, comment_label_, base_edge_label_, ts);
      VLOG(2) << "VariadicRootLookup target=" << graph.schema().get_edge_label_name(mat_edge_label_)
              << " parent=" << p << " read=base";
      auto edges = view.get_edges(cur);
      auto it = edges.begin();
      if (it != edges.end()) {
        cur = it.get_vertex();
        cur_label = comment_label_;
        ++depth;
        continue;
      }
    }
    // No outgoing base edge and not a root: node is rootless.
    return std::nullopt;
  }
  THROW_RUNTIME_ERROR(
      "detail::VariadicRelStrategy::ClimbToRoot: cycle detected at node " +
      std::to_string(cur) +
      " — the base edge graph must be a forest without cycles.");
}

void detail::VariadicRelStrategy::CollectSubtree(
    PropertyGraph& graph, timestamp_t ts, vid_t c,
    std::vector<std::pair<vid_t, uint32_t>>& out) const {
  // BFS downward from c using the incoming base-edge CSR.
  // Children of a node x are comment-type nodes that have an outgoing base
  // edge to x, i.e. x's incoming COMMENT→COMMENT base-edge neighbors.
  std::unordered_set<vid_t> seen;
  std::queue<std::pair<vid_t, uint32_t>> q;
  seen.insert(c);
  q.push({c, 0});
  out.push_back({c, 0});
  if (!reply_has_comment_parent_)
    return;

  // GetGenericIncomingGraphView(v_label=A, neighbor_label=B, edge):
  // for a given vertex x with label A, returns all B-labelled neighbors
  // that have a storage edge (neighbor → x). The view is label-constant for
  // the whole BFS — hoist it out of the loop.
  auto view = graph.GetGenericIncomingGraphView(comment_label_, comment_label_,
                                                base_edge_label_, ts);

  while (!q.empty()) {
    auto [x, d] = q.front();
    q.pop();
    auto edges = view.get_edges(x);
    for (auto it = edges.begin(); it != edges.end(); ++it) {
      vid_t child = it.get_vertex();
      if (seen.insert(child).second) {
        out.push_back({child, d + 1});
        q.push({child, d + 1});
      }
    }
  }
}

GenericView detail::VariadicRelStrategy::MaterializedRoots(
    PropertyGraph& graph, timestamp_t ts) const {
  return reversed_output_
      ? graph.GetGenericIncomingGraphView(comment_label_, root_label_,
                                          mat_edge_label_, ts)
      : graph.GetGenericOutgoingGraphView(comment_label_, root_label_,
                                          mat_edge_label_, ts);
}

void detail::VariadicRelStrategy::SetRoot(PropertyGraph& graph, timestamp_t ts,
                                          vid_t x, std::optional<vid_t> root,
                                          UpdateTransaction* txn,
                                          Allocator* alloc) const {
  auto view = MaterializedRoots(graph, ts);
  auto edges = view.get_edges(x);
  auto it = edges.begin();
  const bool hasCurrent = it != edges.end();
  const auto current = hasCurrent ? it.get_vertex() : kInvalidVid;
  if (hasCurrent && root && current == *root)
    return;
  std::vector<std::pair<vid_t, vid_t>> upserts, deletes;
  if (hasCurrent)
    deletes.emplace_back(x, current);
  if (root)
    upserts.emplace_back(x, *root);
  ApplyMatEdgeChanges(graph, ts, upserts, deletes, txn, alloc);
}

int detail::VariadicRelStrategy::CountOutgoingBaseEdges(PropertyGraph& graph,
                                                        timestamp_t ts,
                                                        vid_t x) const {
  int cnt = 0;
  if (reply_has_comment_parent_) {
    auto view = graph.GetGenericOutgoingGraphView(
        comment_label_, comment_label_, base_edge_label_, ts);
    for (auto it = view.get_edges(x).begin(); it != view.get_edges(x).end();
         ++it)
      ++cnt;
  }
  if (reply_has_post_parent_) {
    auto view = graph.GetGenericOutgoingGraphView(comment_label_, root_label_,
                                                  base_edge_label_, ts);
    for (auto it = view.get_edges(x).begin(); it != view.get_edges(x).end();
         ++it)
      ++cnt;
  }
  return cnt;
}

// ---------------------------------------------------------------------------
// VariadicRelStrategy — public interface (embedded / ts=0 path)
// ---------------------------------------------------------------------------

void detail::VariadicRelStrategy::OnEdgeInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, vid_t src, vid_t dst, Allocator& alloc) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  // REPLYOF storage direction: src = child (comment), dst = parent.
  // n:1 FD check: after insert, src must have exactly 1 outgoing base edge.
  int cnt = CountOutgoingBaseEdges(graph, ts, src);
  if (cnt > 1) {
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: n:1 constraint violation at comment "
        "node " +
        std::to_string(src) +
        " (outgoing base edge count = " + std::to_string(cnt) +
        "). The base edge graph must be a forest — "
        "each node may have at most one parent.");
  }
  // Climb to the root Post from the parent node.
  auto root_depth = ClimbToRoot(graph, ts, dst, dst_label, true);
  if (!root_depth)
    return;  // Parent is rootless → whole subtree stays ⊥.
  auto [root, depth_p] = *root_depth;
  uint32_t depth_c = depth_p + 1;

  // BFS subtree of the new child c; set ROOT_POST for qualifying nodes.
  std::vector<std::pair<vid_t, uint32_t>> subtree;
  CollectSubtree(graph, ts, src, subtree);
  for (auto& [x, rel_d] : subtree) {
    uint32_t abs_depth = depth_c + rel_d;
    if (abs_depth >= lower_ && abs_depth <= upper_) {
      SetRoot(graph, ts, x, root, /*txn=*/nullptr, &alloc);
    }
    // Nodes outside [lower,upper] stay ⊥ (c was rootless → subtree was all ⊥).
  }
}

void detail::VariadicRelStrategy::OnEdgeDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, vid_t src, vid_t dst) {
  (void) src_label;
  (void) dst_label;
  (void) dst;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  // Notification fires BEFORE the base edge is removed → subtree is intact.
  std::vector<std::pair<vid_t, uint32_t>> subtree;
  CollectSubtree(graph, ts, src, subtree);
  for (auto& [x, rel_d] : subtree) {
    (void) rel_d;
    SetRoot(graph, ts, x, std::nullopt, /*txn=*/nullptr, /*alloc=*/nullptr);
  }
}

// ---------------------------------------------------------------------------
// VariadicRelStrategy — server (MVCC) overrides
// ---------------------------------------------------------------------------

void detail::VariadicRelStrategy::OnEdgeInserted(UpdateTransaction& txn,
                                                 label_t edge_label,
                                                 label_t src_label,
                                                 label_t dst_label, vid_t src,
                                                 vid_t dst) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  int cnt = CountOutgoingBaseEdges(graph, ts, src);
  if (cnt > 1) {
    THROW_RUNTIME_ERROR(
        "VariadicRelStrategy: n:1 constraint violation at comment "
        "node " +
        std::to_string(src) + " (count=" + std::to_string(cnt) +
        "). The base edge graph must be a forest.");
  }
  auto root_depth = ClimbToRoot(graph, ts, dst, dst_label, true);
  if (!root_depth)
    return;
  auto [root, depth_p] = *root_depth;
  uint32_t depth_c = depth_p + 1;

  std::vector<std::pair<vid_t, uint32_t>> subtree;
  CollectSubtree(graph, ts, src, subtree);
  for (auto& [x, rel_d] : subtree) {
    uint32_t abs_depth = depth_c + rel_d;
    if (abs_depth >= lower_ && abs_depth <= upper_) {
      SetRoot(graph, ts, x, root, &txn, /*alloc=*/nullptr);
    }
  }
}

void detail::VariadicRelStrategy::OnEdgeDeleted(UpdateTransaction& txn,
                                                label_t edge_label,
                                                label_t src_label,
                                                label_t dst_label, vid_t src,
                                                vid_t dst) {
  (void) src_label;
  (void) dst_label;
  (void) dst;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();

  // Notification fires BEFORE the base edge is removed → subtree is intact.
  std::vector<std::pair<vid_t, uint32_t>> subtree;
  CollectSubtree(graph, ts, src, subtree);
  for (auto& [x, rel_d] : subtree) {
    (void) rel_d;
    SetRoot(graph, ts, x, std::nullopt, &txn, /*alloc=*/nullptr);
  }
}

// ---------------------------------------------------------------------------
// VariadicRelStrategy — batch implementations (two-phase compute/apply)
// ---------------------------------------------------------------------------

void detail::VariadicRelStrategy::ApplyBatchInsertAtOnce(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn,
    Allocator* alloc) {
  if (edges.size() < kBatchParallelThreshold) {
    ApplyBatchInsertSerial(graph, ts, dst_label, edges, txn, alloc);
  } else {
    ApplyBatchInsertParallel(graph, ts, dst_label, edges, txn, alloc);
  }
}

void detail::VariadicRelStrategy::ApplyBatchDeleteAtOnce(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn) {
  if (edges.size() < kBatchParallelThreshold) {
    ApplyBatchDeleteSerial(graph, ts, dst_label, edges, txn);
  } else {
    ApplyBatchDeleteParallel(graph, ts, dst_label, edges, txn);
  }
}

void detail::VariadicRelStrategy::ApplyMatEdgeChanges(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<std::pair<vid_t, vid_t>>& upserts,
    const std::vector<std::pair<vid_t, vid_t>>& deletes, UpdateTransaction* txn,
    Allocator* alloc) const {
  const auto sourceLabel = reversed_output_ ? root_label_ : comment_label_;
  const auto targetLabel = reversed_output_ ? comment_label_ : root_label_;
  // Changes are computed in logical child/root order; only this write boundary
  // converts them to the physical RETURN endpoint order.
  // Deletes first, then upserts (a node whose root changed appears in both).
  if (!deletes.empty()) {
    std::vector<std::tuple<vid_t, vid_t>> to_del;
    to_del.reserve(deletes.size());
    for (const auto& [child, root] : deletes)
      to_del.emplace_back(reversed_output_ ? root : child,
                          reversed_output_ ? child : root);
    if (txn) {
      const auto status = txn->BatchDeleteEdges(
          sourceLabel, targetLabel, mat_edge_label_, to_del);
      if (!status.ok())
        THROW_RUNTIME_ERROR("VariadicRelStrategy: batch delete failed: " +
                            status.ToString());
    } else if (fill_registry_ != nullptr) {
      fill_registry_->CascadeBatchDeleteEdges(
          graph, ts, sourceLabel, targetLabel, mat_edge_label_, to_del, alloc);
    } else {
      auto status = graph.BatchDeleteEdges(sourceLabel, targetLabel,
                                           mat_edge_label_, to_del);
      if (!status.ok()) {
        THROW_RUNTIME_ERROR(
            "detail::VariadicRelStrategy::ApplyMatEdgeChanges: batch delete "
            "failed: " +
            status.ToString());
      }
    }
  }
  if (!upserts.empty()) {
    std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> to_add;
    to_add.reserve(upserts.size());
    for (auto& [x, r] : upserts) {
      to_add.emplace_back(reversed_output_ ? r : x,
                          reversed_output_ ? x : r, std::vector<Property>{});
    }
    if (txn) {
      const auto status = txn->BatchAddEdges(
          sourceLabel, targetLabel, mat_edge_label_, to_add);
      if (!status.ok())
        THROW_RUNTIME_ERROR("VariadicRelStrategy: batch insert failed: " +
                            status.ToString());
    } else {
      if (alloc == nullptr)
        THROW_RUNTIME_ERROR(
            "detail::VariadicRelStrategy::ApplyMatEdgeChanges: null allocator "
            "on embedded path");
      if (fill_registry_ != nullptr) {
        fill_registry_->CascadeBatchAddEdges(
            graph, ts, sourceLabel, targetLabel, mat_edge_label_, to_add,
            *alloc);
      } else {
        // For bundled tables the CSR grows per vertex on demand, and Size()
        // is an O(total-edges) scan. Only pre-grow non-bundled row tables.
        bool is_bundled =
            graph.schema()
                .get_edge_properties(sourceLabel, targetLabel,
                                     mat_edge_label_)
                .empty();
        if (!is_bundled) {
          const auto& edge_table = graph.get_edge_table(
              sourceLabel, targetLabel, mat_edge_label_);
          size_t new_size = edge_table.Size() + to_add.size();
          if (new_size > edge_table.Capacity()) {
            size_t new_cap =
                new_size < 4096 ? 4096 : new_size + (new_size + 4) / 5;
            auto status = graph.EnsureCapacity(
                sourceLabel, targetLabel, mat_edge_label_, new_cap);
            if (!status.ok()) {
              LOG(WARNING) << "VariadicRelStrategy: EnsureCapacity failed: "
                           << status.ToString();
              return;
            }
          }
        }
        graph.BatchAddEdges(sourceLabel, targetLabel, mat_edge_label_,
                            to_add, ts, *alloc);
      }
    }
  }
}
namespace {



// One batch edge with its climb result precomputed once (root + depth of
// src). Rootless edges carry depth_c == UINT32_MAX and root == -1.
struct VariadicBatchEdge {
  vid_t src;
  vid_t dst;
  vid_t root;
  uint32_t depth_c;
};

// Dedup + climb once per batch edge, then sort shallow-first (ancestor
// subtrees before descendants, so the coverage dedup is exact in the serial
// path) and by src within a depth (CSR locality of the subtree BFS).
template <typename ClimbFn, typename EdgeList>
std::vector<VariadicBatchEdge> PrecomputeClimbs(const EdgeList& edges,
                                                ClimbFn&& climb) {
  std::vector<VariadicBatchEdge> out;
  out.reserve(edges.size());
  for (auto& [src, dst] : edges) {
    auto rd = climb(dst);
    if (rd) {
      out.push_back({src, dst, rd->first, rd->second + 1});
    } else {
      out.push_back({src, dst, static_cast<vid_t>(-1), UINT32_MAX});
    }
  }
  std::sort(out.begin(), out.end(), [](const auto& a, const auto& b) {
    if (a.depth_c != b.depth_c)
      return a.depth_c < b.depth_c;
    return a.src < b.src;
  });
  return out;
}

// Sort + unique mat-edge change lists. Parallel workers may collect the same
// node twice (an ancestor/descendant pair split across workers), and the
// reads are idempotent, so dedup at merge time is sufficient.
void DedupChanges(std::vector<std::pair<vid_t, vid_t>>& changes) {
  std::sort(changes.begin(), changes.end());
  changes.erase(std::unique(changes.begin(), changes.end()), changes.end());
}
}  // namespace



void detail::VariadicRelStrategy::ApplyBatchInsertSerial(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn,
    Allocator* alloc) {
  if (edges.empty())
    return;

  std::vector<std::pair<vid_t, vid_t>> sd = edges;
  std::sort(sd.begin(), sd.end());
  sd.erase(std::unique(sd.begin(), sd.end()), sd.end());

  auto depthEdges = PrecomputeClimbs(
      sd, [&](vid_t dst) { return ClimbToRoot(graph, ts, dst, dst_label, true); });

  // Compute phase: BFS each uncovered subtree once, collect mat-edge
  // changes (idempotent read of the current ROOT_POST target — the
  // SetRoot-equivalent check) WITHOUT writing.
  std::vector<std::pair<vid_t, vid_t>> upserts, deletes;
  std::unordered_set<vid_t> handled;
  auto mat_view = MaterializedRoots(graph, ts);

  for (auto& be : depthEdges) {
    if (be.depth_c == UINT32_MAX)
      continue;  // rootless — subtree stays ⊥.
    if (handled.count(be.src))
      continue;  // Subtree already covered.

    int cnt = CountOutgoingBaseEdges(graph, ts, be.src);
    if (cnt > 1) {
      THROW_RUNTIME_ERROR(
          "VariadicRelStrategy: n:1 constraint violation at comment "
          "node " +
          std::to_string(be.src) +
          " (outgoing base edge count = " + std::to_string(cnt) +
          "). The base edge graph must be a forest — each node may have at "
          "most one parent.");
    }

    std::vector<std::pair<vid_t, uint32_t>> subtree;
    CollectSubtree(graph, ts, be.src, subtree);
    for (auto& [x, rel_d] : subtree) {
      handled.insert(x);
      uint32_t abs_depth = be.depth_c + rel_d;
      if (abs_depth < lower_ || abs_depth > upper_)
        continue;
      auto mat_edges = mat_view.get_edges(x);
      auto it = mat_edges.begin();
      bool has_cur = (it != mat_edges.end());
      vid_t cur_root = has_cur ? it.get_vertex() : static_cast<vid_t>(-1);
      if (has_cur && cur_root == be.root)
        continue;  // Already correct.
      if (has_cur)
        deletes.emplace_back(x, cur_root);
      upserts.emplace_back(x, be.root);
    }
  }

  // Apply phase: one batch write per direction on the mat table.
  DedupChanges(upserts);
  DedupChanges(deletes);
  ApplyMatEdgeChanges(graph, ts, upserts, deletes, txn, alloc);
}

void detail::VariadicRelStrategy::ApplyBatchInsertParallel(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn,
    Allocator* alloc) {
  if (edges.empty())
    return;

  std::vector<std::pair<vid_t, vid_t>> sd = edges;
  std::sort(sd.begin(), sd.end());
  sd.erase(std::unique(sd.begin(), sd.end()), sd.end());

  auto depthEdges = PrecomputeClimbs(
      sd, [&](vid_t dst) { return ClimbToRoot(graph, ts, dst, dst_label, true); });

  // Split the depth-sorted edge list across workers. Coverage dedup uses a
  // per-worker `handled` set: an ancestor/descendant pair split across
  // workers may process the same subtree twice, but the compute phase is
  // read-only and the final DedupChanges at merge makes duplicates harmless
  // (SetRoot idempotence).
  const size_t num_edges = depthEdges.size();
  auto num_threads = std::min<size_t>(
      MaintenancePoolThreads(),
      (num_edges + kBatchMinEdgesPerThread - 1) / kBatchMinEdgesPerThread);
  if (num_threads < 1)
    num_threads = 1;

  using ChangeList = std::vector<std::pair<vid_t, vid_t>>;
  std::vector<ChangeList> worker_upserts(num_threads),
      worker_deletes(num_threads);

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  for (size_t w = 0; w < num_threads; ++w) {
    const size_t begin = num_edges * w / num_threads;
    const size_t end = num_edges * (w + 1) / num_threads;
    workers.emplace_back([&, w, begin, end]() {
      try {
        auto& upserts = worker_upserts[w];
        auto& deletes = worker_deletes[w];
        std::unordered_set<vid_t> handled;
        auto mat_view = MaterializedRoots(graph, ts);

        for (size_t i = begin;
             i < end && !failed.load(std::memory_order_relaxed); ++i) {
          const auto& be = depthEdges[i];
          if (be.depth_c == UINT32_MAX)
            continue;
          if (handled.count(be.src))
            continue;

          int cnt = CountOutgoingBaseEdges(graph, ts, be.src);
          if (cnt > 1) {
            THROW_RUNTIME_ERROR(
                "VariadicRelStrategy: n:1 constraint violation at "
                "comment node " +
                std::to_string(be.src) +
                " (outgoing base edge count = " + std::to_string(cnt) +
                "). The base edge graph must be a "
                "forest.");
          }

          std::vector<std::pair<vid_t, uint32_t>> subtree;
          CollectSubtree(graph, ts, be.src, subtree);
          for (auto& [x, rel_d] : subtree) {
            handled.insert(x);
            uint32_t abs_depth = be.depth_c + rel_d;
            if (abs_depth < lower_ || abs_depth > upper_)
              continue;
            auto mat_edges = mat_view.get_edges(x);
            auto it = mat_edges.begin();
            bool has_cur = (it != mat_edges.end());
            vid_t cur_root = has_cur ? it.get_vertex() : static_cast<vid_t>(-1);
            if (has_cur && cur_root == be.root)
              continue;
            if (has_cur)
              deletes.emplace_back(x, cur_root);
            upserts.emplace_back(x, be.root);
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
    throw std::runtime_error("ApplyBatchInsertParallel: worker failed: " +
                             first_error);
  }

  // Merge worker lists, dedup, then one serial batch apply.
  ChangeList upserts, deletes;
  for (auto& v : worker_upserts)
    upserts.insert(upserts.end(), v.begin(), v.end());
  for (auto& v : worker_deletes)
    deletes.insert(deletes.end(), v.begin(), v.end());
  DedupChanges(upserts);
  DedupChanges(deletes);
  ApplyMatEdgeChanges(graph, ts, upserts, deletes, txn, alloc);
}

void detail::VariadicRelStrategy::ApplyBatchDeleteSerial(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn) {
  if (edges.empty())
    return;

  std::vector<std::pair<vid_t, vid_t>> sd = edges;
  std::sort(sd.begin(), sd.end());
  sd.erase(std::unique(sd.begin(), sd.end()), sd.end());

  // Depth precompute reflects the pre-delete state (notification fires
  // before the base edges are removed), and orders ancestor subtrees first
  // for the coverage dedup. Rootless edges are NOT skipped: their subtree
  // may still need clearing under the pre-delete graph state.
  auto depthEdges = PrecomputeClimbs(
      sd, [&](vid_t dst) { return ClimbToRoot(graph, ts, dst, dst_label, true); });

  std::vector<std::pair<vid_t, vid_t>> deletes;
  std::unordered_set<vid_t> handled;
  auto mat_view = MaterializedRoots(graph, ts);

  for (auto& be : depthEdges) {
    if (handled.count(be.src))
      continue;  // Subtree already cleared.

    std::vector<std::pair<vid_t, uint32_t>> subtree;
    CollectSubtree(graph, ts, be.src, subtree);
    for (auto& [x, rel_d] : subtree) {
      (void) rel_d;
      handled.insert(x);
      auto mat_edges = mat_view.get_edges(x);
      auto it = mat_edges.begin();
      if (it != mat_edges.end())
        deletes.emplace_back(x, it.get_vertex());
    }
  }

  DedupChanges(deletes);
  ApplyMatEdgeChanges(graph, ts, /*upserts=*/{}, deletes, txn,
                      /*alloc=*/nullptr);
}

void detail::VariadicRelStrategy::ApplyBatchDeleteParallel(
    PropertyGraph& graph, timestamp_t ts, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges, UpdateTransaction* txn) {
  if (edges.empty())
    return;

  std::vector<std::pair<vid_t, vid_t>> sd = edges;
  std::sort(sd.begin(), sd.end());
  sd.erase(std::unique(sd.begin(), sd.end()), sd.end());

  auto depthEdges = PrecomputeClimbs(
      sd, [&](vid_t dst) { return ClimbToRoot(graph, ts, dst, dst_label, true); });

  const size_t num_edges = depthEdges.size();
  auto num_threads = std::min<size_t>(
      MaintenancePoolThreads(),
      (num_edges + kBatchMinEdgesPerThread - 1) / kBatchMinEdgesPerThread);
  if (num_threads < 1)
    num_threads = 1;

  using ChangeList = std::vector<std::pair<vid_t, vid_t>>;
  std::vector<ChangeList> worker_deletes(num_threads);

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::string first_error;
  std::vector<std::thread> workers;
  workers.reserve(num_threads);

  for (size_t w = 0; w < num_threads; ++w) {
    const size_t begin = num_edges * w / num_threads;
    const size_t end = num_edges * (w + 1) / num_threads;
    workers.emplace_back([&, w, begin, end]() {
      try {
        auto& deletes = worker_deletes[w];
        std::unordered_set<vid_t> handled;
        auto mat_view = MaterializedRoots(graph, ts);

        for (size_t i = begin;
             i < end && !failed.load(std::memory_order_relaxed); ++i) {
          const auto& be = depthEdges[i];
          if (handled.count(be.src))
            continue;

          std::vector<std::pair<vid_t, uint32_t>> subtree;
          CollectSubtree(graph, ts, be.src, subtree);
          for (auto& [x, rel_d] : subtree) {
            (void) rel_d;
            handled.insert(x);
            auto mat_edges = mat_view.get_edges(x);
            auto it = mat_edges.begin();
            if (it != mat_edges.end())
              deletes.emplace_back(x, it.get_vertex());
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
    throw std::runtime_error("ApplyBatchDeleteParallel: worker failed: " +
                             first_error);
  }

  ChangeList deletes;
  for (auto& v : worker_deletes)
    deletes.insert(deletes.end(), v.begin(), v.end());
  DedupChanges(deletes);
  ApplyMatEdgeChanges(graph, ts, /*upserts=*/{}, deletes, txn,
                      /*alloc=*/nullptr);
}

void detail::VariadicRelStrategy::OnEdgesBatchInserted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges,
    Allocator& alloc) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  if (edges.empty())
    return;
  ApplyBatchInsertAtOnce(graph, ts, dst_label, edges, /*txn=*/nullptr, &alloc);
}

void detail::VariadicRelStrategy::OnEdgesBatchDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  if (edges.empty())
    return;
  ApplyBatchDeleteAtOnce(graph, ts, dst_label, edges, /*txn=*/nullptr);
}

void detail::VariadicRelStrategy::OnEdgesBatchInserted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  if (edges.empty())
    return;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  ApplyBatchInsertAtOnce(graph, ts, dst_label, edges, /*txn=*/&txn,
                         /*alloc=*/nullptr);
}

void detail::VariadicRelStrategy::OnEdgesBatchDeleted(
    UpdateTransaction& txn, label_t edge_label, label_t src_label,
    label_t dst_label, const std::vector<std::pair<vid_t, vid_t>>& edges) {
  (void) src_label;
  if (!has_nonzero_output_ || edge_label != base_edge_label_)
    return;
  if (edges.empty())
    return;
  PropertyGraph& graph = txn.graph();
  timestamp_t ts = txn.timestamp();
  ApplyBatchDeleteAtOnce(graph, ts, dst_label, edges, /*txn=*/&txn);
}

}  // namespace neug
