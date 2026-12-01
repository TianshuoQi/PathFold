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


bool PatternMaterializedIndex::TryApplyTwoHopCountNodeFastPath(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& changes, int64_t sign, UpdateTransaction* txn) {
  // This specialization deliberately excludes directed, filtered, multi-label,
  // recursive and relationship-target patterns. In particular, it never takes
  // over the BI maintainers. All state below belongs to this notification, so
  // transaction aborts and catalog rebuilds cannot leave stale degree caches.
  if (neug::fill::env(neug::fill::Flag::DisableFactorizedTwoHopCount) ||
      changes.empty() ||
      fill_type_ != static_cast<uint8_t>(FillEntryType::NODE) ||
      predicate_expr_ || grouped_count_node_pos_ || distinct_count_node_pos_)
    return false;
  const auto shape = UndirectedTwoHopCountShape(
      pattern_ir_, path_edges_, node_all_labels_, aggregate_columns_, anchor_pos_);
  if (!shape) return false;
  const auto [left, right, middle, outer] = *shape;
  const auto middleLabel = node_all_labels_[middle].front();
  const auto outerLabel = node_all_labels_[outer].front();

  // Notifications see the graph containing the changed physical edges:
  // INSERT runs after adding them, DELETE before removing them. If L(m) is
  // the visible left degree and R(m,a) the visible right multiplicity, then
  // F(high)-F(low) = dL*R + L*dR - dL*dR. This counts a walk touched on both
  // hops once, including using one physical edge twice and parallel edges.
  struct MiddleDelta { int64_t left = 0; int64_t degree = -1; };
  const size_t middleCount = graph.GetVertexSet(middleLabel, ts).size();
  const size_t anchorCount = graph.GetVertexSet(anchor_label_, ts).size();
  auto useDense = [&](size_t size) {
    // Bound each dense buffer to 16 MiB and avoid clearing a large domain
    // for a tiny update. Sparse domains retain the hash-based implementation.
    return size <= (1U << 20) &&
           (size <= 4096 || size / 16 <= changes.size());
  };
  const bool denseMiddle = useDense(middleCount);
  const bool denseAnchor = useDense(anchorCount);
  std::vector<MiddleDelta> middleArray(denseMiddle ? middleCount : 0);
  phmap::flat_hash_map<vid_t, MiddleDelta> middles;
  if (!denseMiddle) middles.reserve(std::min(middleCount, changes.size()));
  std::vector<vid_t> changedMiddles;
  auto middleAt = [&](vid_t m) -> MiddleDelta& {
    return denseMiddle ? middleArray.at(m) : middles[m];
  };
  const auto& table = changes.front().identity;
  auto matchesTable = [&](size_t hop) {
    const auto& info = path_edges_[hop];
    return table.edgeLabel == info.edge_labels.front() &&
           std::pair(table.srcLabel, table.dstLabel) ==
               info.physical_label_pairs.front();
  };
  const bool changesLeft = matchesTable(left), changesRight = matchesTable(right);
  if (!changesLeft && !changesRight) return false;
  auto increment = [](int64_t& count) {
    if (count == std::numeric_limits<int64_t>::max())
      THROW_RUNTIME_ERROR("Two-hop COUNT degree overflow");
    ++count;
  };
  auto orient = [&](const auto& edge, label_t endpoint, auto&& visit) {
    if (edge.srcLabel == middleLabel && edge.dstLabel == endpoint)
      visit(edge.src, edge.dst);
    if (edge.dstLabel == middleLabel && edge.srcLabel == endpoint)
      visit(edge.dst, edge.src);
  };
  for (const auto& change : changes) {
    const auto& edge = change.identity;
    if (!edge.valid() || edge.edgeLabel != table.edgeLabel ||
        edge.srcLabel != table.srcLabel || edge.dstLabel != table.dstLabel)
      return false;
    if (changesLeft)
      orient(edge, outerLabel, [&](vid_t m, vid_t) {
        auto& delta = middleAt(m);
        if (delta.left == 0) changedMiddles.push_back(m);
        increment(delta.left);
      });
  }
  auto views = [&](size_t hop, label_t endpoint) {
    std::vector<GenericView> result;
    const auto& info = path_edges_[hop];
    const auto [src, dst] = info.physical_label_pairs.front();
    const auto label = info.edge_labels.front();
    if (src == middleLabel && dst == endpoint)
      result.push_back(graph.GetGenericOutgoingGraphView(src, dst, label, ts));
    if (dst == middleLabel && src == endpoint)
      result.push_back(graph.GetGenericIncomingGraphView(dst, src, label, ts));
    return result;
  };
  const auto leftViews = views(left, outerLabel);
  const auto rightViews = views(right, anchor_label_);
  if (leftViews.empty() || rightViews.empty()) return false;
  std::vector<__int128> deltaArray(denseAnchor ? anchorCount : 0, 0);
  phmap::flat_hash_map<vid_t, __int128> deltas;
  if (!denseAnchor) deltas.reserve(std::min(anchorCount, changes.size()));
  std::vector<vid_t> touched;
  auto add = [&](vid_t a, int64_t count) {
    if (count == 0) return;
    auto& delta = denseAnchor ? deltaArray.at(a) : deltas[a];
    if (delta == 0) touched.push_back(a);
    delta += count;
  };
  for (auto m : changedMiddles) {
    const auto count = middleAt(m).left;
    for (const auto& view : rightViews)
      for (auto a : view.get_edges(m)) add(a, count);
  }
  auto addRight = [&](vid_t m, vid_t a) {
    auto& delta = middleAt(m);
    if (delta.degree < 0) {
      delta.degree = 0;
      // Iterate visible CSR entries instead of counting physical slots:
      // tombstones and future-timestamp edges must not contribute.
      for (const auto& view : leftViews)
        for (auto neighbor : view.get_edges(m)) {
          (void) neighbor;
          increment(delta.degree);
        }
      if (delta.degree < delta.left)
        THROW_RUNTIME_ERROR("Two-hop COUNT changes exceed visible degree");
    }
    add(a, delta.degree - delta.left);
  };
  if (changesRight)
    for (const auto& change : changes)
      orient(change.identity, anchor_label_, addRight);

  std::vector<AggregatedTargetRow> rows;
  rows.reserve(touched.size());
  for (auto a : touched) {
    const auto delta = denseAnchor ? deltaArray.at(a) : deltas.at(a);
    if (delta < 0 || delta > std::numeric_limits<int64_t>::max())
      THROW_RUNTIME_ERROR("Two-hop COUNT delta out of range");
    AggregatedTargetRow row;
    row.anchorSrc = a;
    row.anchorSrcLabel = anchor_label_;
    row.columnContribs.resize(aggregate_columns_.size(),
                             Property::from_int64(static_cast<int64_t>(delta)));
    rows.push_back(std::move(row));
  }
  FlushAggregatedNodeWriteback(graph, ts, rows, sign, txn);
  if (fill_registry_)
    fill_registry_->RecordMaintenancePath(target_name_, "factorized_two_hop",
                                           changes.size(), rows.size());
  return true;
}

bool PatternMaterializedIndex::TryApplyOneHopCountNodeFastPath(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign,
    UpdateTransaction* txn) {
  if (sortedChanges.empty() ||
      fill_type_ != static_cast<uint8_t>(FillEntryType::NODE)) {
    return false;
  }
  if (predicate_expr_ != nullptr || aggregate_columns_.size() != 1) {
    return false;
  }
  const auto& col = aggregate_columns_[0];
  if (col.funcType != AggregateFuncType::kCount || col.astExpr != nullptr ||
      col.isFinalizer ||
      col.targetPropId < 0 || col.targetType != DataTypeId::kInt64) {
    return false;
  }
  if (pattern_ir_.nodesInfo.size() != 2 || pattern_ir_.relsInfo.size() != 1 ||
      path_edges_.size() != 1 || anchor_pos_ >= node_labels_.size()) {
    return false;
  }

  const auto& rel = pattern_ir_.relsInfo[0];
  // Preserve the shortcut's single-table restriction after storage-label
  // deduplication; one storage label need not mean one endpoint-label table.
  if (rel.relType != common::QueryRelType::NON_RECURSIVE ||
      rel.edgeType == common::EdgeType::UNDIRECTED ||
      rel.relLabels.size() != 1) {
    return false;
  }
  const uint32_t physicalSrcPos =
      rel.edgeType == common::EdgeType::INCOMING ? rel.dstNodeIdx
                                                 : rel.srcNodeIdx;
  const uint32_t physicalDstPos =
      rel.edgeType == common::EdgeType::INCOMING ? rel.srcNodeIdx
                                                 : rel.dstNodeIdx;
  const uint32_t otherPos =
      physicalSrcPos == anchor_pos_
          ? physicalDstPos
          : (physicalDstPos == anchor_pos_ ? physicalSrcPos : UINT32_MAX);
  if (otherPos == UINT32_MAX || otherPos >= node_labels_.size()) {
    return false;
  }

  const label_t edgeLabel = path_edges_[0].edge_label;
  const label_t anchorLabel = node_labels_[anchor_pos_];
  const label_t otherLabel = node_labels_[otherPos];
  const bool anchorIsSrc = physicalSrcPos == anchor_pos_;

  std::unordered_map<vid_t, int64_t> deltaByAnchor;
  deltaByAnchor.reserve(sortedChanges.size());
  for (const auto& change : sortedChanges) {
    const auto& edge = change.identity;
    if (!edge.valid() || edge.edgeLabel != edgeLabel) {
      return false;
    }
    if (anchorIsSrc) {
      if (edge.srcLabel != anchorLabel || edge.dstLabel != otherLabel) {
        return false;
      }
      auto& delta = deltaByAnchor[edge.src];
      delta = TypedAdd(Property::from_int64(delta), Property::from_int64(1),
                       sign, DataTypeId::kInt64).as_int64();
    } else {
      if (edge.srcLabel != otherLabel || edge.dstLabel != anchorLabel) {
        return false;
      }
      auto& delta = deltaByAnchor[edge.dst];
      delta = TypedAdd(Property::from_int64(delta), Property::from_int64(1),
                       sign, DataTypeId::kInt64).as_int64();
    }
  }
  if (deltaByAnchor.empty()) {
    return true;
  }

  auto colBase = graph.GetVertexPropertyColumn(anchor_label_, col.targetPropId);
  if (colBase == nullptr) {
    THROW_RUNTIME_ERROR(common::stringFormat(
        "Missing target column for one-hop COUNT fast path: {}",
        target_name_));
  }

  std::vector<std::pair<vid_t, Property>> updates;
  updates.reserve(deltaByAnchor.size());
  for (const auto& [anchorVid, delta] : deltaByAnchor) {
    const auto cur = colBase->get_prop(anchorVid);
    int64_t current = 0;
    if (cur.type() != DataTypeId::kEmpty) {
      current = cur.as_int64();
    }
    auto value = TypedAdd(Property::from_int64(current),
                          Property::from_int64(delta), 1, col.targetType);
    ValidateStoredAggregateCount(target_name_, col, cur,
                                 Property::from_int64(delta), +1, value,
                                 anchorVid);
    updates.emplace_back(anchorVid, std::move(value));
  }

  if (txn) {
    if (!txn->UpdateVertexPropertyBatch(anchor_label_, col.targetPropId,
                                        updates, max_maintenance_workers_)) {
      THROW_RUNTIME_ERROR(common::stringFormat(
          "Batch vertex property update failed for FILL target {} column {}",
          target_name_, col.targetPropId));
    }
  } else {
    for (const auto& [anchorVid, value] : updates) {
      graph.UpdateVertexProperty(anchor_label_, anchorVid, col.targetPropId,
                                 value, ts);
    }
  }
  return true;
}

bool PatternMaterializedIndex::TryApplyDirectedTwoHopDegreeCountNodeFastPath(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes,
    int64_t sign, UpdateTransaction* txn) {
  struct CacheGuard {
    std::unique_ptr<DirectedCountCache>& cache;
    bool success = false;
    ~CacheGuard() { if (!success) cache.reset(); }
  } guard{directed_count_cache_};
  if (neug::fill::env(neug::fill::Flag::DisableDirectedTwoHopCount)) {
    directed_count_cache_.reset();
    return false;
  }
  if (changes.empty() ||
      fill_type_ != static_cast<uint8_t>(FillEntryType::NODE) || predicate_expr_ ||
      grouped_count_node_pos_ || distinct_count_node_pos_ ||
      pattern_ir_.nodesInfo.size() != 3 || pattern_ir_.relsInfo.size() != 2 ||
      path_edges_.size() != 2 || aggregate_columns_.empty() ||
      std::any_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& c) {
                    return c.funcType != AggregateFuncType::kCount || c.astExpr ||
                           c.isFinalizer || c.targetPropId < 0 ||
                           c.targetType != DataTypeId::kInt64;
                  })) return false;
  const auto& table = changes.front().identity;
  int event = -1;
  for (size_t i = 0; i < 2; ++i) {
    const auto& rel = pattern_ir_.relsInfo[i];
    if (rel.relType != common::QueryRelType::NON_RECURSIVE ||
        rel.edgeType == common::EdgeType::UNDIRECTED || rel.srcNodeIdx == rel.dstNodeIdx)
      return false;
    if (std::find(path_edges_[i].edge_labels.begin(), path_edges_[i].edge_labels.end(),
                  table.edgeLabel) != path_edges_[i].edge_labels.end()) {
      if (event != -1) return false;  // Repeated occurrences need ownership.
      event = static_cast<int>(i);
    }
  }
  if (event < 0) return false;
  auto source = [](const auto& r) { return r.edgeType == common::EdgeType::INCOMING ? r.dstNodeIdx : r.srcNodeIdx; };
  auto destination = [](const auto& r) { return r.edgeType == common::EdgeType::INCOMING ? r.srcNodeIdx : r.dstNodeIdx; };
  const auto& eventRel = pattern_ir_.relsInfo[event];
  const auto& otherRel = pattern_ir_.relsInfo[1 - event];
  const auto es = source(eventRel), ed = destination(eventRel);
  const auto os = source(otherRel), od = destination(otherRel);
  const auto middle = es == os || es == od ? es : ed == os || ed == od ? ed : UINT32_MAX;
  if (middle == UINT32_MAX || middle == anchor_pos_ ||
      (es != anchor_pos_ && ed != anchor_pos_ && os != anchor_pos_ && od != anchor_pos_))
    return false;
  const auto outer = es == middle ? ed : es;
  const auto opposite = os == middle ? od : os;
  if (outer == opposite) return false;
  const auto allowed = [&](size_t pos, label_t label) {
    const auto& labels = node_all_labels_.at(pos);
    return std::find(labels.begin(), labels.end(), label) != labels.end();
  };
  if (!allowed(es, table.srcLabel) || !allowed(ed, table.dstLabel)) return false;
  const bool middleIsSource = es == middle;
  const auto middleLabel = middleIsSource ? table.srcLabel : table.dstLabel;
  const bool eventTouchesAnchor = es == anchor_pos_ || ed == anchor_pos_;
  const bool anchorIsSource = es == anchor_pos_;
  if (!eventTouchesAnchor && opposite != anchor_pos_) return false;
  std::vector<GenericView> views;
  std::vector<EdgeTableSubscription> viewTables;
  const auto& hop = path_edges_[1 - event];
  for (auto label : hop.edge_labels) {
    for (const auto& [src, dst] : hop.physical_label_pairs) {
      if (!allowed(os, src) || !allowed(od, dst) ||
          !graph.schema().has_edge_label(src, dst, label))
        continue;
      if (os == middle && src == middleLabel) {
        views.push_back(graph.GetGenericOutgoingGraphView(src, dst, label, ts));
        viewTables.push_back({label, src, dst});
      }
      if (od == middle && dst == middleLabel) {
        views.push_back(graph.GetGenericIncomingGraphView(dst, src, label, ts));
        viewTables.push_back({label, src, dst});
      }
    }
  }
  if (views.empty()) return false;
  std::shared_ptr<DirectedCountCache::Entries> neighborCache;
  if (ts == 0 && !neug::fill::env(neug::fill::Flag::DisableDirectCountCache)) {
    if (!directed_count_cache_) directed_count_cache_ = std::make_unique<DirectedCountCache>();
    auto& cache = *directed_count_cache_;
    if (views.size() == 1)
      neighborCache = cache.get(graph, size_t(1 - event), middleLabel,
                                 viewTables.front(), eventTouchesAnchor);
    auto found = cache.entries.find({size_t(event), middleLabel});
    if (found != cache.entries.end()) {
      const auto actual = graph.EdgeNum(table.srcLabel, table.edgeLabel, table.dstLabel);
      const bool enough = actual >= changes.size();
      const auto before = sign > 0 && enough ? actual - changes.size() : actual;
      if (!enough || found->second->table != EdgeTableSubscription{table.edgeLabel, table.srcLabel, table.dstLabel} ||
          found->second->edgeCount != before ||
          found->second->domain != graph.LidNum(middleLabel)) {
        cache.bytes -= found->second->domain * sizeof(uint64_t);
        cache.entries.erase(found);
      } else {
        found->second->invalidate();
        found->second->edgeCount = sign > 0 ? actual : actual - changes.size();
      }
    }
  } else
    directed_count_cache_.reset();
  const uint32_t neighborEpoch = neighborCache ? neighborCache->epoch : 0;
  const size_t vertices = graph.LidNum(anchor_label_);
  const bool dense = vertices <= (size_t{1} << 20);
  const size_t workerCap = changes.size() >= (size_t{1} << 19) ? 12 : 8;
  const size_t memoryCap = vertices ? std::max<size_t>(1, (size_t{64} << 20) / (vertices * sizeof(int64_t))) : 1;
  const size_t workers = std::max<size_t>(1, std::min<size_t>(
      {max_maintenance_workers_, workerCap, memoryCap, (changes.size() + 8191) / 8192}));
  std::vector<std::vector<int64_t>> counts(workers);
  std::vector<phmap::flat_hash_map<vid_t, int64_t>> sparse(workers);
  std::vector<std::exception_ptr> errors(workers);
  const auto middleDomain = graph.LidNum(middleLabel);
  auto kernel = [&]<bool Dense, bool Degree, bool SingleView>(size_t worker) {
    auto& local = counts[worker];
    auto& hash = sparse[worker];
    // First-touch each counter buffer on its worker. Initializing them on
    // the caller can put every random update on a remote NUMA node.
    if constexpr (Dense) local.assign(vertices, 0);
    else hash.reserve(std::min(vertices, changes.size() / workers));
    auto add = [&](vid_t a, int64_t amount) {
      if (!amount) return;
      if constexpr (Dense) {
        auto& total = local.at(a);
        if (__builtin_add_overflow(total, amount, &total))
          THROW_RUNTIME_ERROR("Directed count overflow");
      } else {
        auto& total = hash[a];
        if (__builtin_add_overflow(total, amount, &total))
          THROW_RUNTIME_ERROR("Directed count overflow");
      }
    };
    const auto begin = changes.size() * worker / workers;
    const auto end = changes.size() * (worker + 1) / workers;
    for (size_t i = begin; i < end; ++i) {
      const auto& edge = changes[i].identity;
      if (!edge.valid() || edge.edgeLabel != table.edgeLabel ||
          edge.srcLabel != table.srcLabel || edge.dstLabel != table.dstLabel)
        THROW_RUNTIME_ERROR("Mixed physical tables in COUNT delta batch");
      if (i + 16 < end) {
        const auto& later = changes[i + 16].identity;
        const auto m = middleIsSource ? later.src : later.dst;
        if (m < middleDomain) {
          if (neighborCache) __builtin_prefetch(neighborCache->values.get() + m, 0, 1);
          else {
            if constexpr (SingleView) __builtin_prefetch(views[0].get_edges(m).start_ptr, 0, 1);
            else for (const auto& view : views) __builtin_prefetch(view.get_edges(m).start_ptr, 0, 1);
          }
        }
      }
      const auto m = middleIsSource ? edge.src : edge.dst;
      if constexpr (Degree) {
        int64_t degree = 0;
        if constexpr (SingleView) {
          uint32_t cached = DirectedCountCache::unknown;
          if (neighborCache) {
            const auto entry = neighborCache->values[m].load(std::memory_order_relaxed);
            if (uint32_t(entry >> 32) == neighborEpoch) cached = uint32_t(entry);
          }
          if (cached == DirectedCountCache::unknown) {
            degree = count_visible_neighbors(views[0].get_edges(m));
            if (neighborCache && uint64_t(degree) < DirectedCountCache::empty)
              neighborCache->values[m].store((uint64_t(neighborEpoch) << 32) | uint32_t(degree), std::memory_order_relaxed);
          } else degree = static_cast<int64_t>(cached);
        }
        else for (const auto& view : views) {
          const auto value = count_visible_neighbors(view.get_edges(m));
          if (__builtin_add_overflow(degree, value, &degree))
            THROW_RUNTIME_ERROR("Directed degree overflow");
        }
        add(anchorIsSource ? edge.src : edge.dst, degree);
      } else {
        if constexpr (SingleView) {
          uint32_t cached = DirectedCountCache::unknown;
          if (neighborCache) {
            const auto entry = neighborCache->values[m].load(std::memory_order_relaxed);
            if (uint32_t(entry >> 32) == neighborEpoch) cached = uint32_t(entry);
          }
          if (cached != DirectedCountCache::unknown && cached != DirectedCountCache::multiple) {
            if (cached != DirectedCountCache::empty) add(static_cast<vid_t>(cached), 1);
          } else {
            uint32_t encoded = DirectedCountCache::empty;
            for (auto a : views[0].get_edges(m)) {
              add(a, 1);
              if (encoded == DirectedCountCache::empty && a < DirectedCountCache::empty) encoded = a;
              else encoded = DirectedCountCache::multiple;
            }
            if (neighborCache) neighborCache->values[m].store((uint64_t(neighborEpoch) << 32) | encoded, std::memory_order_relaxed);
          }
        } else {
          for (const auto& view : views)
            for (auto a : view.get_edges(m)) add(a, 1);
        }
      }
    }
  };
  auto select = [&]<bool Dense, bool Degree>(size_t worker) {
    if (views.size() == 1) kernel.template operator()<Dense, Degree, true>(worker);
    else kernel.template operator()<Dense, Degree, false>(worker);
  };
  auto run = [&](size_t worker) {
    try {
      if (dense) {
        if (eventTouchesAnchor) select.template operator()<true, true>(worker);
        else select.template operator()<true, false>(worker);
      } else {
        if (eventTouchesAnchor) select.template operator()<false, true>(worker);
        else select.template operator()<false, false>(worker);
      }
    } catch (...) { errors[worker] = std::current_exception(); }
  };
  RunCountWorkers(workers, run);
  for (const auto& error : errors) if (error) {
    directed_count_cache_.reset();
    std::rethrow_exception(error);
  }
  std::vector<AggregatedTargetRow> rows;
  auto append = [&](vid_t a, int64_t count) {
    if (!count) return;
    AggregatedTargetRow row;
    row.anchorSrc = a; row.anchorSrcLabel = anchor_label_;
    row.columnContribs.assign(aggregate_columns_.size(), Property::from_int64(count));
    rows.push_back(std::move(row));
  };
  if (dense) {
    for (size_t a = 0; a < vertices; ++a) {
      int64_t total = 0;
      for (const auto& values : counts)
        if (__builtin_add_overflow(total, values[a], &total))
          THROW_RUNTIME_ERROR("Directed two-hop COUNT merge overflow");
      append(static_cast<vid_t>(a), total);
    }
  } else {
    for (size_t i = 1; i < workers; ++i)
      for (const auto& [a, count] : sparse[i]) {
        auto& total = sparse[0][a];
        if (__builtin_add_overflow(total, count, &total))
          THROW_RUNTIME_ERROR("Directed two-hop COUNT merge overflow");
      }
    for (const auto& [a, count] : sparse[0]) append(a, count);
  }
  try { FlushAggregatedNodeWriteback(graph, ts, rows, sign, txn); }
  catch (...) { directed_count_cache_.reset(); throw; }
  if (fill_registry_) fill_registry_->RecordMaintenancePath(
      target_name_, "anchored_degree", changes.size(), rows.size());
  guard.success = true;
  return true;
}

bool PatternMaterializedIndex::TryApplySimpleTwoHopDerivedRelBatch(
    PropertyGraph& graph, timestamp_t ts,
    const EdgeChangeBatch& sortedChanges, int64_t sign,
    UpdateTransaction* txn) {
  if (!txn || sortedChanges.empty() || (sign != -1 && sign != 1) ||
      !simple_two_hop_derived_rel_source_ || source_runtime_ ||
      fill_type_ != static_cast<uint8_t>(FillEntryType::REL) ||
      anchor_edge_pos_ != UINT32_MAX || !aggregate_columns_.empty() ||
      !row_count_column_.empty() || predicate_expr_ ||
      pattern_ir_.nodesInfo.size() != 3 ||
      pattern_ir_.relsInfo.size() != 2 || path_edges_.size() != 2 ||
      node_all_labels_.size() != 3 || anchor_label_pairs_.size() != 1)
    return false;
  const auto& schema = graph.schema();
  const auto& first = pattern_ir_.relsInfo[0];
  const auto& second = pattern_ir_.relsInfo[1];
  if (anchor_src_pos_ >= 3 || anchor_dst_pos_ >= 3 ||
      first.srcNodeIdx >= 3 || first.dstNodeIdx >= 3 ||
      second.srcNodeIdx >= 3 || second.dstNodeIdx >= 3 ||
      node_all_labels_[anchor_src_pos_].size() != 1 ||
      node_all_labels_[first.dstNodeIdx].size() != 1 ||
      node_all_labels_[anchor_dst_pos_].size() != 1)
    return false;
  const label_t person = node_all_labels_[anchor_src_pos_].front();
  const label_t middle = node_all_labels_[first.dstNodeIdx].front();
  const label_t destination = node_all_labels_[anchor_dst_pos_].front();
  const label_t located = path_edges_[0].edge_label;
  const label_t partof = path_edges_[1].edge_label;
  if (located == partof ||
      first.relType != common::QueryRelType::NON_RECURSIVE ||
      second.relType != common::QueryRelType::NON_RECURSIVE ||
      first.edgeType != common::EdgeType::OUTGOING ||
      second.edgeType != common::EdgeType::OUTGOING ||
      first.srcNodeIdx != anchor_src_pos_ ||
      first.dstNodeIdx != second.srcNodeIdx ||
      second.dstNodeIdx != anchor_dst_pos_ ||
      anchor_src_pos_ == first.dstNodeIdx ||
      anchor_dst_pos_ == first.dstNodeIdx ||
      anchor_src_pos_ == anchor_dst_pos_ ||
      anchor_src_label_ != person || anchor_dst_label_ != destination ||
      anchor_label_pairs_.front() != std::pair{person, destination} ||
      node_all_labels_[anchor_src_pos_] != std::vector<label_t>{person} ||
      node_all_labels_[first.dstNodeIdx] != std::vector<label_t>{middle} ||
      node_all_labels_[anchor_dst_pos_] != std::vector<label_t>{destination} ||
      !path_edges_[0].is_outgoing || !path_edges_[1].is_outgoing ||
      path_edges_[0].edge_labels != std::vector<label_t>{located} ||
      path_edges_[1].edge_labels != std::vector<label_t>{partof} ||
      path_edges_[0].physical_label_pairs !=
          std::vector<std::pair<label_t, label_t>>{{person, middle}} ||
      path_edges_[1].physical_label_pairs !=
          std::vector<std::pair<label_t, label_t>>{{middle, destination}} ||
      !schema.has_edge_label(person, destination, anchor_edge_label_))
    return false;

  const auto& table = sortedChanges.front().identity;
  const bool changedLocated = table.edgeLabel == located &&
      table.srcLabel == person && table.dstLabel == middle;
  const bool changedPartof = table.edgeLabel == partof &&
      table.srcLabel == middle && table.dstLabel == destination;
  if (!changedLocated && !changedPartof)
    return false;
  const bool profile = FillMaintenanceProfileEnabled();
  using Clock = std::chrono::steady_clock;
  const auto started = profile ? Clock::now() : Clock::time_point{};
  const auto kind = sign > 0 ? EdgeChangeKind::INSERT : EdgeChangeKind::DELETE;
  std::unordered_set<PhysicalEdgeIdentity, PhysicalEdgeIdentityHash>
      changedIdentities;
  changedIdentities.reserve(sortedChanges.size());
  for (const auto& change : sortedChanges) {
    const auto& edge = change.identity;
    if (change.kind != kind || edge.oeOffset < 0 ||
        edge.edgeLabel != table.edgeLabel ||
        edge.srcLabel != table.srcLabel ||
        edge.dstLabel != table.dstLabel ||
        !changedIdentities.insert(edge).second)
      return false;
  }
  const auto validated = profile ? Clock::now() : Clock::time_point{};

  const auto locatedOut = graph.GetGenericOutgoingGraphView(
      person, middle, located, ts);
  const auto partofOut = graph.GetGenericOutgoingGraphView(
      middle, destination, partof, ts);
  std::vector<std::pair<vid_t, vid_t>> endpoints;
  endpoints.reserve(sortedChanges.size());
  if (changedLocated) {
    for (const auto& change : sortedChanges) {
      const auto& edge = change.identity;
      for (auto country : partofOut.get_edges(edge.dst))
        endpoints.emplace_back(edge.src, country);
    }
  } else {
    const auto locatedIn = graph.GetGenericIncomingGraphView(
        middle, person, located, ts);
    for (const auto& change : sortedChanges) {
      const auto& edge = change.identity;
      for (auto source : locatedIn.get_edges(edge.src))
        endpoints.emplace_back(source, edge.dst);
    }
  }
  const auto expanded = profile ? Clock::now() : Clock::time_point{};
  std::sort(endpoints.begin(), endpoints.end());
  const auto sorted = profile ? Clock::now() : Clock::time_point{};
  if (fill_registry_)
    fill_registry_->RecordMaintenancePath(target_name_, "anchored_derivation",
                                           sortedChanges.size(),
                                           endpoints.size());
  if (endpoints.empty())
    return true;

  // Every FILL input row creates a physical target edge, including parallel
  // paths with the same endpoints.  The homogeneous physical-edge batch
  // changes exactly one of the two relation tables, so each enumerated path
  // contributes exactly one target insertion or deletion.  Check the current
  // source and target multiplicities before writing to avoid silently
  // accepting a stale or previously set-valued materialization.
  const auto target = graph.GetGenericOutgoingGraphView(
      person, destination, anchor_edge_label_, ts);
  for (size_t begin = 0; begin < endpoints.size();) {
    size_t end = begin + 1;
    while (end < endpoints.size() && endpoints[end] == endpoints[begin])
      ++end;
    const auto [source, destination] = endpoints[begin];
    const size_t changedPaths = end - begin;
    size_t currentPaths = 0;
    const auto cities = locatedOut.get_edges(source);
    for (auto cityEdge = cities.begin(); cityEdge != cities.end(); ++cityEdge) {
      const vid_t city = cityEdge.get_vertex();
      const auto countries = partofOut.get_edges(city);
      for (auto countryEdge = countries.begin();
           countryEdge != countries.end(); ++countryEdge) {
        if (countryEdge.get_vertex() == destination)
          ++currentPaths;
      }
    }
    size_t targetPaths = 0;
    const auto targetEdges = target.get_edges(source);
    for (auto it = targetEdges.begin(); it != targetEdges.end(); ++it)
      if (it.get_vertex() == destination)
        ++targetPaths;
    if (currentPaths < changedPaths ||
        targetPaths != currentPaths - (sign > 0 ? changedPaths : 0))
      THROW_RUNTIME_ERROR(
          "Two-hop derived REL source/target multiplicity mismatch");
    begin = end;
  }
  const auto verified = profile ? Clock::now() : Clock::time_point{};
  if (sign > 0) {
    const auto status = txn->BatchAddEdges(person, destination,
                                           anchor_edge_label_, endpoints);
    if (!status.ok())
      THROW_RUNTIME_ERROR("Two-hop derived REL insert failed: " +
                          status.ToString());
  } else {
    std::vector<std::tuple<vid_t, vid_t>> deletions;
    deletions.reserve(endpoints.size());
    for (const auto& [source, destination] : endpoints)
      deletions.emplace_back(source, destination);
    const auto status = txn->BatchDeleteEdges(person, destination,
                                               anchor_edge_label_, deletions);
    if (!status.ok())
      THROW_RUNTIME_ERROR("Two-hop derived REL delete failed: " +
                          status.ToString());
  }
  if (profile)
    LOG(INFO) << "DerivedTwoHopProfile target=" << target_name_
              << " sign=" << sign << " events=" << sortedChanges.size()
              << " paths=" << endpoints.size()
              << " validate_ns=" << std::chrono::duration_cast<
                     std::chrono::nanoseconds>(validated - started).count()
              << " expand_ns=" << std::chrono::duration_cast<
                     std::chrono::nanoseconds>(expanded - validated).count()
              << " sort_ns=" << std::chrono::duration_cast<
                     std::chrono::nanoseconds>(sorted - expanded).count()
              << " verify_ns=" << std::chrono::duration_cast<
                     std::chrono::nanoseconds>(verified - sorted).count()
              << " write_ns=" << std::chrono::duration_cast<
                     std::chrono::nanoseconds>(Clock::now() - verified).count();
  return true;
}

}  // namespace neug
