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
// FillIndexMaintenanceRegistry — thread-safe implementation (S1)
// ---------------------------------------------------------------------------

void FillIndexMaintenanceRegistry::registerSubscriptionsLocked(
    const std::shared_ptr<PatternMaterializedIndex>& maintainer) {
  const auto& exact_tables = maintainer->watched_edge_tables();
  for (const auto& table : exact_tables) {
    auto& subscribers =
        edge_table_maintainers_[table.edge_label][table.src_label]
                               [table.dst_label];
    if (std::find(subscribers.begin(), subscribers.end(), maintainer) ==
        subscribers.end()) {
      subscribers.push_back(maintainer);
    }
  }
  for (auto edge_label : maintainer->watched_edge_labels()) {
    const bool registered =
        std::any_of(exact_tables.begin(), exact_tables.end(),
                    [edge_label](const EdgeTableSubscription& table) {
                      return table.edge_label == edge_label;
                    });
    if (!registered) {
      LOG(WARNING) << "Skipping FILL maintainer registration for edge label "
                   << static_cast<uint32_t>(edge_label)
                   << ": maintainer has no matching physical "
                      "(src_label, dst_label) subscription";
    }
  }
  // Also register for vertex property changes (Issue 8).
  for (auto& [v_label, prop_id] : maintainer->watched_vertex_properties()) {
    auto& subscribers = vertex_prop_maintainers_[v_label][prop_id];
    if (std::find(subscribers.begin(), subscribers.end(), maintainer) == subscribers.end())
      subscribers.push_back(maintainer);
  }
}

void FillIndexMaintenanceRegistry::rebuildSubscriptionsLocked() {
  edge_table_maintainers_.clear();
  vertex_prop_maintainers_.clear();
  for (const auto& [_, maintainer] : maintainers_by_index_) {
    registerSubscriptionsLocked(maintainer);
  }
  rebuildMirrorPairsLocked();
}

void FillIndexMaintenanceRegistry::Register(
    const std::string& indexName,
    std::shared_ptr<PatternMaterializedIndex> maintainer,
    std::optional<std::pair<uint64_t, uint64_t>> catalogIdentity) {
  // NOTE: NOT mutex-protected. Must only be called from within the PopulateFn
  // callback, which is invoked under the internal mutex in
  // ensurePopulatedLocked.
  maintainer->source_catalog_identity_ = catalogIdentity;
  auto [it, inserted] =
      maintainers_by_index_.emplace(indexName, std::move(maintainer));
  if (!inserted) {
    return;
  }
  registerSubscriptionsLocked(it->second);
  rebuildMirrorPairsLocked();
}

void FillIndexMaintenanceRegistry::RegisterStaged(
    const std::string& indexName, StagedFillDependencies dependencies) {
  staged_dependencies_[indexName] = std::move(dependencies);
  has_staged_dependencies_.store(true, std::memory_order_release);
}

void FillIndexMaintenanceRegistry::AssertStagedVertexMutationAllowed(
    label_t label, int property_id) const {
  if (!has_staged_dependencies_.load(std::memory_order_acquire)) return;
  std::lock_guard<std::mutex> lg(mutex_);
  for (const auto& [name, dependencies] : staged_dependencies_) {
    const bool affects = property_id < 0 ? dependencies.vertex_labels.contains(label)
        : std::find(dependencies.vertex_properties.begin(), dependencies.vertex_properties.end(),
                    std::pair{label, property_id}) != dependencies.vertex_properties.end();
    if (affects)
      THROW_RUNTIME_ERROR("Staged COUNT/SUM FILL '" + name +
          "' has no incremental maintenance for this source change. "
          "DROP the index before changing its source data, then rebuild it.");
  }
}

void FillIndexMaintenanceRegistry::AssertStagedEdgeMutationAllowed(
    label_t edge_label, label_t src_label, label_t dst_label, int property_id) const {
  if (!has_staged_dependencies_.load(std::memory_order_acquire)) return;
  std::lock_guard<std::mutex> lg(mutex_);
  const EdgeTableSubscription table{edge_label, src_label, dst_label};
  for (const auto& [name, dependencies] : staged_dependencies_) {
    const bool affects = property_id < 0
        ? std::find(dependencies.edge_tables.begin(), dependencies.edge_tables.end(), table) != dependencies.edge_tables.end()
        : std::find(dependencies.edge_properties.begin(), dependencies.edge_properties.end(),
                    std::pair{table, property_id}) != dependencies.edge_properties.end();
    if (affects)
      THROW_RUNTIME_ERROR("Staged COUNT/SUM FILL '" + name +
          "' has no incremental maintenance for this source change. "
          "DROP the index before changing its source data, then rebuild it.");
  }
}

void FillIndexMaintenanceRegistry::AssertStagedVertexPropertyAllowed(
    const Schema& schema, label_t label, const std::string& property) const {
  if (!has_staged_dependencies_.load(std::memory_order_acquire)) return;
  if (property == schema.get_vertex_primary_key_name(label)) {
    AssertStagedVertexMutationAllowed(label);
    return;
  }
  const auto names = schema.get_vertex_property_names(label);
  const auto found = std::find(names.begin(), names.end(), property);
  if (found != names.end()) AssertStagedVertexMutationAllowed(label, std::distance(names.begin(), found));
}

void FillIndexMaintenanceRegistry::AssertStagedEdgePropertyAllowed(
    const Schema& schema, label_t edge_label, label_t src_label,
    label_t dst_label, const std::string& property) const {
  if (!has_staged_dependencies_.load(std::memory_order_acquire)) return;
  const auto names = schema.get_edge_property_names(src_label, dst_label, edge_label);
  const auto found = std::find(names.begin(), names.end(), property);
  if (found != names.end()) AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label,
                                                            std::distance(names.begin(), found));
}

bool FillIndexMaintenanceRegistry::Unregister(const std::string& indexName) {
  std::lock_guard<std::mutex> lg(mutex_);
  const auto erased = maintainers_by_index_.erase(indexName) + staged_dependencies_.erase(indexName);
  has_staged_dependencies_.store(!staged_dependencies_.empty(), std::memory_order_release);
  registered_index_names_.erase(indexName);
  if (erased == 0) {
    return false;
  }
  rebuildSubscriptionsLocked();
  return true;
}

void FillIndexMaintenanceRegistry::SetPopulateCallback(PopulateFn fn) {
  std::lock_guard<std::mutex> lg(mutex_);
  populateFn_ = std::move(fn);
  edge_table_maintainers_.clear();
  registered_index_names_.clear();
  vertex_prop_maintainers_.clear();
  maintainers_by_index_.clear();
  staged_dependencies_.clear();
  has_staged_dependencies_.store(false, std::memory_order_release);
  needs_refresh_ = false;
  checked_ = false;
}

void FillIndexMaintenanceRegistry::Clear() {
  std::lock_guard<std::mutex> lg(mutex_);
  edge_table_maintainers_.clear();
  registered_index_names_.clear();
  vertex_prop_maintainers_.clear();
  maintainers_by_index_.clear();
  staged_dependencies_.clear();
  has_staged_dependencies_.store(false, std::memory_order_release);
  checked_ = false;
  needs_refresh_ = false;  // full clear: no deferred refresh needed
}

void FillIndexMaintenanceRegistry::ScheduleRefresh() {
  rebuild(false);
}

void FillIndexMaintenanceRegistry::RebuildPreservingCleanSourceInitialization() {
  rebuild(true);
}

void FillIndexMaintenanceRegistry::rebuild(
    bool preserve_clean_source_initialization) {
  std::lock_guard<std::mutex> lg(mutex_);
  // Populate immediately (not lazy) so that GetMaintainersCached() also sees
  // the new maintainers.  A DELETE right after FILL DDL uses
  // GetMaintainersCached which skips ensurePopulated() — if we only set a
  // needs_refresh_ flag, the DELETE finds an empty registry and the
  // incremental index is never maintained.
  if (populateFn_) {
    // Retain only an in-process comparison source. populateFn_ still creates
    // new maintainers, physical pipelines, catalog rewrite states and complete
    // subscriptions. Failed/reopen/ordinary rebuilds never enter this branch.
    decltype(maintainers_by_index_) previous;
    if (preserve_clean_source_initialization)
      previous = std::move(maintainers_by_index_);
    edge_table_maintainers_.clear();
    registered_index_names_.clear();
    vertex_prop_maintainers_.clear();
    maintainers_by_index_.clear();
    staged_dependencies_.clear();
    has_staged_dependencies_.store(false, std::memory_order_release);
    needs_refresh_ = false;
    checked_ = false;
    populateFn_(*this);
    for (const auto& [name, maintainer] : maintainers_by_index_) {
      const auto old = previous.find(name);
      if (old != previous.end() &&
          maintainer->ReuseCleanSourceInitialization(*old->second))
        RecordSourceInitializationReuse(maintainer->target_name());
    }
    checked_ = true;
  }
}

void FillIndexMaintenanceRegistry::RefreshNew() {
  std::lock_guard<std::mutex> lg(mutex_);
  LOG(INFO) << "FillIndexMaintenanceRegistry::RefreshNew() called, "
            << "current subscribed edge-group count: "
            << edge_table_maintainers_.size();
  if (populateFn_)
    populateFn_(*this);
  LOG(INFO) << "FillIndexMaintenanceRegistry::RefreshNew() done, "
            << "subscribed edge-group count: "
            << edge_table_maintainers_.size();
}

void FillIndexMaintenanceRegistry::ensurePopulatedLocked() {
  // Caller must hold mutex_.
  if (!populateFn_)
    return;
  if (needs_refresh_) {
    // A FILL DDL ran since last populate: clear stale entries and repopulate.
    edge_table_maintainers_.clear();
    registered_index_names_.clear();
    vertex_prop_maintainers_.clear();
    maintainers_by_index_.clear();
    staged_dependencies_.clear();
    has_staged_dependencies_.store(false, std::memory_order_release);
    needs_refresh_ = false;
    checked_ = false;
    populateFn_(*this);
    checked_ = true;
    return;
  }
  // Once populated, skip even if there are no physical-table subscriptions
  // (e.g. 0 catalog entries).
  if (checked_)
    return;
  populateFn_(*this);  // calls Register() (no lock needed: caller holds it)
  checked_ = true;
}

std::vector<std::shared_ptr<PatternMaterializedIndex>>
FillIndexMaintenanceRegistry::GetMaintainers(label_t edge_label,
                                             label_t src_label,
                                             label_t dst_label) {
  std::lock_guard<std::mutex> lg(mutex_);
  ensurePopulatedLocked();
  std::vector<std::shared_ptr<PatternMaterializedIndex>> result;
  auto edge_it = edge_table_maintainers_.find(edge_label);
  if (edge_it == edge_table_maintainers_.end())
    return result;
  auto src_it = edge_it->second.find(src_label);
  if (src_it == edge_it->second.end())
    return result;
  auto dst_it = src_it->second.find(dst_label);
  if (dst_it == src_it->second.end())
    return result;
  for (const auto& maintainer : dst_it->second) {
    if (std::find(result.begin(), result.end(), maintainer) == result.end()) {
      result.push_back(maintainer);
    }
  }
  return result;
}

bool FillIndexMaintenanceRegistry::empty() const {
  std::lock_guard<std::mutex> lg(mutex_);
  return edge_table_maintainers_.empty();
}

std::vector<std::shared_ptr<PatternMaterializedIndex>>
FillIndexMaintenanceRegistry::GetMaintainersCached(label_t edge_label,
                                                   label_t src_label,
                                                   label_t dst_label) {
  std::lock_guard<std::mutex> lg(mutex_);
  std::vector<std::shared_ptr<PatternMaterializedIndex>> result;
  auto edge_it = edge_table_maintainers_.find(edge_label);
  if (edge_it == edge_table_maintainers_.end())
    return result;
  auto src_it = edge_it->second.find(src_label);
  if (src_it == edge_it->second.end())
    return result;
  auto dst_it = src_it->second.find(dst_label);
  if (dst_it == src_it->second.end())
    return result;
  for (const auto& maintainer : dst_it->second) {
    if (std::find(result.begin(), result.end(), maintainer) == result.end()) {
      result.push_back(maintainer);
    }
  }
  return result;
}

std::vector<std::shared_ptr<PatternMaterializedIndex>>
FillIndexMaintenanceRegistry::OrderMaintainersForMutation(
    const std::vector<std::shared_ptr<PatternMaterializedIndex>>& maintainers,
    bool is_insert) const {
  const size_t count = maintainers.size();
  if (count < 2) {
    return maintainers;
  }

  // Include intermediate producers which do not subscribe to this particular
  // base event. For R -> P -> D and a consumer of both R and D, ordering only
  // this callback list misses P -> D -> consumer and double-counts the change
  // (an anti-join can even retract a row which was never materialized).
  std::vector<std::shared_ptr<PatternMaterializedIndex>> allMaintainers;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    allMaintainers.reserve(maintainers_by_index_.size() + count);
    for (const auto& [name, maintainer] : maintainers_by_index_) {
      (void) name;
      allMaintainers.push_back(maintainer);
    }
  }
  for (const auto& maintainer : maintainers)
    if (std::find(allMaintainers.begin(), allMaintainers.end(), maintainer) ==
        allMaintainers.end())
      allMaintainers.push_back(maintainer);

  // Follow actual maintainer outputs, not just target edge labels. Independent
  // property FILLs on KNOWS all read the carrier's membership, but updating one
  // column does not change that membership or the other columns. Treating each
  // as a producer of the whole label creates false cycles; their blocked
  // remainder can then discard a real dependency such as ROOT_POST -> weight.
  std::vector<std::vector<size_t>> directConsumers(allMaintainers.size());
  for (size_t producer = 0; producer < allMaintainers.size(); ++producer) {
    for (size_t consumer = 0; consumer < allMaintainers.size(); ++consumer) {
      if (producer != consumer &&
          allMaintainers[consumer]->depends_on_relation_output(
              *allMaintainers[producer]))
        directConsumers[producer].push_back(consumer);
    }
  }

  // A producer P precedes every transitive consumer C for DELETE. INSERT
  // reverses that edge, so C observes the old derived relations/properties
  // before P publishes its delta; nested cascades advance C to the new state.
  std::vector<std::vector<size_t>> outgoing(count);
  std::vector<size_t> indegree(count, 0);
  for (size_t producer = 0; producer < count; ++producer) {
    const auto source = std::find(allMaintainers.begin(), allMaintainers.end(),
                                  maintainers[producer]) - allMaintainers.begin();
    std::vector<bool> reachable(allMaintainers.size(), false);
    std::vector<size_t> pending{static_cast<size_t>(source)};
    reachable[source] = true;
    for (size_t i = 0; i < pending.size(); ++i) {
      for (const auto next : directConsumers[pending[i]]) {
        if (!reachable[next]) {
          reachable[next] = true;
          pending.push_back(next);
        }
      }
    }
    for (size_t consumer = 0; consumer < count; ++consumer) {
      const auto target = std::find(allMaintainers.begin(), allMaintainers.end(),
                                    maintainers[consumer]) - allMaintainers.begin();
      if (producer == consumer || !reachable[target]) {
        continue;
      }
      const size_t from = is_insert ? consumer : producer;
      const size_t to = is_insert ? producer : consumer;
      if (std::find(outgoing[from].begin(), outgoing[from].end(), to) ==
          outgoing[from].end()) {
        outgoing[from].push_back(to);
        ++indegree[to];
      }
    }
  }
  // Equivalent COUNT paths share one producer regardless of mutation kind.
  // This dependency orders both callback collection and source writeback.
  for (size_t consumer = 0; consumer < count; ++consumer) {
    const auto producer = maintainers[consumer]->mirror_producer_.lock();
    if (!producer) continue;
    const auto found = std::find(maintainers.begin(), maintainers.end(), producer);
    if (found == maintainers.end()) continue;
    const auto from = size_t(found - maintainers.begin());
    if (std::find(outgoing[from].begin(), outgoing[from].end(), consumer) ==
        outgoing[from].end()) {
      outgoing[from].push_back(consumer);
      ++indegree[consumer];
    }
  }

  std::vector<std::shared_ptr<PatternMaterializedIndex>> ordered;
  ordered.reserve(count);
  std::vector<bool> emitted(count, false);
  for (size_t emitted_count = 0; emitted_count < count; ++emitted_count) {
    size_t next = count;
    // Stable Kahn ordering: unrelated maintainers retain registry order.
    for (size_t i = 0; i < count; ++i) {
      if (!emitted[i] && indegree[i] == 0) {
        next = i;
        break;
      }
    }
    if (next == count) {
      LOG(WARNING) << "Cycle detected while ordering FILL maintainers for a "
                      "shared edge mutation; retaining registry order for "
                      "the cyclic remainder";
      for (size_t i = 0; i < count; ++i) {
        if (!emitted[i]) {
          ordered.push_back(maintainers[i]);
        }
      }
      return ordered;
    }
    emitted[next] = true;
    ordered.push_back(maintainers[next]);
    for (size_t dependent : outgoing[next]) {
      --indegree[dependent];
    }
  }
  return ordered;
}

std::vector<EdgeTableSubscription>
FillIndexMaintenanceRegistry::OrderEdgeTablesForDeletion(
    const std::vector<EdgeTableSubscription>& tables) const {
  std::lock_guard<std::mutex> guard(mutex_);
  std::vector<std::vector<size_t>> downstream(tables.size());
  std::vector<size_t> indegree(tables.size(), 0);
  for (const auto& [_, maintainer] : maintainers_by_index_) {
    const auto target = maintainer->produced_edge_label();
    if (!target)
      continue;
    const auto& sources = maintainer->watched_edge_tables();
    for (size_t source = 0; source < tables.size(); ++source) {
      if (std::find(sources.begin(), sources.end(), tables[source]) ==
          sources.end())
        continue;
      for (size_t carrier = 0; carrier < tables.size(); ++carrier) {
        if (source == carrier || tables[carrier].edge_label != *target ||
            std::find(downstream[source].begin(), downstream[source].end(),
                      carrier) != downstream[source].end())
          continue;
        downstream[source].push_back(carrier);
        ++indegree[carrier];
      }
    }
  }
  std::vector<EdgeTableSubscription> ordered;
  std::vector<bool> emitted(tables.size(), false);
  for (size_t count = 0; count < tables.size(); ++count) {
    size_t next = tables.size();
    for (size_t i = 0; i < tables.size(); ++i) {
      if (!emitted[i] && indegree[i] == 0) {
        next = i;
        break;
      }
    }
    if (next == tables.size())
      THROW_RUNTIME_ERROR(
          "Cyclic FILL dependencies prevent ordered vertex deletion");
    emitted[next] = true;
    ordered.push_back(tables[next]);
    for (size_t dependent : downstream[next])
      --indegree[dependent];
  }
  return ordered;
}
namespace {



// Derived relations may themselves be inputs to other FILL indexes. Keep the
// cascade synchronous so each downstream matcher observes the graph state
// required by the mutation ordering, but fail clearly instead of overflowing
// the stack if the catalog contains a dependency cycle.
thread_local size_t fill_cascade_depth = 0;
constexpr size_t kMaxFillCascadeDepth = 64;

class FillCascadeDepthGuard {
 public:
  FillCascadeDepthGuard() {
    if (fill_cascade_depth >= kMaxFillCascadeDepth) {
      THROW_RUNTIME_ERROR(
          "FILL maintenance cascade exceeded 64 levels; the materialized "
          "relation dependency graph likely contains a cycle");
    }
    ++fill_cascade_depth;
  }

  ~FillCascadeDepthGuard() { --fill_cascade_depth; }
};

std::vector<PhysicalEdgeIdentity> CascadePhysicalEdges(
    PropertyGraph& graph, timestamp_t ts, label_t srcLabel, label_t dstLabel,
    label_t edgeLabel, const std::vector<std::pair<vid_t, vid_t>>& endpoints) {
  std::map<vid_t, std::unordered_set<vid_t>> destinations;
  for (const auto& [src, dst] : endpoints)
    destinations[src].insert(dst);
  const auto view = graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, edgeLabel, ts);
  std::vector<PhysicalEdgeIdentity> result;
  for (const auto& [src, allowed] : destinations) {
    auto adjacent = view.get_edges(src);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      if (allowed.count(it.get_vertex()) != 0)
        result.push_back({edgeLabel, srcLabel, dstLabel, src, it.get_vertex(),
                          it.get_offset(), -1, it.get_data_ptr()});
    }
  }
  return result;
}

EdgeChangeBatch CascadeChanges(const std::vector<PhysicalEdgeIdentity>& edges,
                                EdgeChangeKind kind) {
  EdgeChangeBatch changes;
  changes.reserve(edges.size());
  for (const auto& edge : edges) {
    EdgeChange change;
    change.kind = kind;
    change.identity = edge;
    change.propertyData = edge.propertyData;
    change.eventId = changes.size();
    changes.push_back(std::move(change));
  }
  return changes;
}
}  // namespace



void FillIndexMaintenanceRegistry::CascadeBatchAddEdges(
    PropertyGraph& graph, timestamp_t ts, label_t src_label,
    label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>& edges,
    Allocator& alloc) {
  if (edges.empty()) {
    return;
  }
  FillCascadeDepthGuard depth_guard;

  // Own the complete raw storage mutation so future maintainers do not need
  // to duplicate capacity policy before entering the cascade gateway.
  const bool is_bundled =
      graph.schema()
          .get_edge_properties(src_label, dst_label, edge_label)
          .empty();
  if (!is_bundled) {
    const auto& edge_table =
        graph.get_edge_table(src_label, dst_label, edge_label);
    const size_t required = edge_table.Size() + edges.size();
    if (required > edge_table.Capacity()) {
      const size_t capacity =
          required < 4096 ? 4096 : required + (required + 4) / 5;
      auto status =
          graph.EnsureCapacity(src_label, dst_label, edge_label, capacity);
      if (!status.ok()) {
        THROW_RUNTIME_ERROR("Cascading FILL batch edge capacity growth "
                            "failed: " +
                            status.ToString());
      }
    }
  }

  std::vector<std::pair<vid_t, vid_t>> endpoints;
  endpoints.reserve(edges.size());
  for (const auto& edge : edges) {
    endpoints.emplace_back(std::get<0>(edge), std::get<1>(edge));
  }
  auto maintainers = OrderMaintainersForMutation(
      GetMaintainersCached(edge_label, src_label, dst_label),
      /*is_insert=*/true);
  // An endpoint pair is not a physical identity. Snapshot just the affected
  // pairs to distinguish new witnesses from pre-existing parallel edges.
  const auto before = maintainers.empty()
                          ? std::vector<PhysicalEdgeIdentity>{}
                          : CascadePhysicalEdges(graph, ts, src_label, dst_label,
                                                  edge_label, endpoints);
  // INSERT matching must see the new edges.
  graph.BatchAddEdges(src_label, dst_label, edge_label, edges, ts, alloc);
  auto inserted = maintainers.empty()
                      ? std::vector<PhysicalEdgeIdentity>{}
                      : CascadePhysicalEdges(graph, ts, src_label, dst_label,
                                              edge_label, endpoints);
  const std::set<PhysicalEdgeIdentity> existing(before.begin(), before.end());
  std::erase_if(inserted, [&](const auto& edge) { return existing.count(edge) != 0; });
  const auto changes = CascadeChanges(inserted, EdgeChangeKind::INSERT);
  for (const auto& maintainer : maintainers) {
    const auto start = std::chrono::steady_clock::now();
    {
      FillWritebackScope writeback(this, maintainer->target_name(),
                                   FillWritebackKind::Insert);
      // [merge] selection: identity-preserving physical changes.
      maintainer->OnEdgesBatchInserted(graph, ts, changes, alloc);
    }
    RecordMaintenanceTime(
        maintainer->target_name(), /*is_insert=*/true,
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start)
            .count());
  }
}

void FillIndexMaintenanceRegistry::CascadeBatchDeleteEdges(
    PropertyGraph& graph, timestamp_t ts, label_t src_label,
    label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t>>& edges, Allocator* alloc) {
  if (edges.empty()) {
    return;
  }
  FillCascadeDepthGuard depth_guard;

  std::vector<std::pair<vid_t, vid_t>> endpoints;
  endpoints.reserve(edges.size());
  for (const auto& edge : edges) {
    endpoints.emplace_back(std::get<0>(edge), std::get<1>(edge));
  }

  // DELETE matching must see the old edges, so propagate before removing the
  // current level's physical batch.
  auto maintainers = OrderMaintainersForMutation(
      GetMaintainersCached(edge_label, src_label, dst_label),
      /*is_insert=*/false);
  const auto physical = maintainers.empty()
                            ? std::vector<PhysicalEdgeIdentity>{}
                            : CascadePhysicalEdges(graph, ts, src_label, dst_label,
                                                    edge_label, endpoints);
  const auto changes = CascadeChanges(physical, EdgeChangeKind::DELETE);
  for (const auto& maintainer : maintainers) {
    const auto start = std::chrono::steady_clock::now();
    {
      FillWritebackScope writeback(this, maintainer->target_name(),
                                   FillWritebackKind::Delete);
      // [merge] selection: identity-preserving physical changes.
      maintainer->OnEdgesBatchDeleted(graph, ts, changes, alloc);
    }
    RecordMaintenanceTime(
        maintainer->target_name(), /*is_insert=*/false,
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start)
            .count());
  }

  auto status =
      graph.BatchDeleteEdges(src_label, dst_label, edge_label, edges);
  if (!status.ok()) {
    THROW_RUNTIME_ERROR("Cascading FILL batch edge delete failed: " +
                        status.ToString());
  }
}

std::vector<std::shared_ptr<PatternMaterializedIndex>>
FillIndexMaintenanceRegistry::GetVertexPropMaintainers(label_t vertex_label,
                                                       int prop_id) {
  std::lock_guard<std::mutex> lg(mutex_);
  ensurePopulatedLocked();
  auto it = vertex_prop_maintainers_.find(vertex_label);
  if (it == vertex_prop_maintainers_.end())
    return {};
  auto jt = it->second.find(prop_id);
  if (jt == it->second.end())
    return {};
  return jt->second;
}

std::vector<std::shared_ptr<PatternMaterializedIndex>>
FillIndexMaintenanceRegistry::GetVertexMaintainersCached(label_t vertex_label) {
  std::lock_guard<std::mutex> lock(mutex_);
  std::vector<std::shared_ptr<PatternMaterializedIndex>> result;
  for (const auto& [name, maintainer] : maintainers_by_index_) {
    const auto& labels = maintainer->watched_vertex_lifecycles();
    if (std::find(labels.begin(), labels.end(), vertex_label) != labels.end())
      result.push_back(maintainer);
  }
  return result;
}

void FillIndexMaintenanceRegistry::OnVertexInserted(
    UpdateTransaction& txn, label_t label, vid_t vid) {
  for (const auto& maintainer : OrderMaintainersForMutation(
           GetVertexMaintainersCached(label), true)) {
    FillMaintenanceProfiler::Callback callback_time;
    maintainer->OnVertexInserted(txn, label, vid);
  }
}

void FillIndexMaintenanceRegistry::OnVertexDeleted(
    UpdateTransaction& txn, label_t label, vid_t vid) {
  for (const auto& maintainer : OrderMaintainersForMutation(
           GetVertexMaintainersCached(label), false)) {
    FillMaintenanceProfiler::Callback callback_time;
    maintainer->OnVertexDeleted(txn, label, vid);
  }
}

void FillIndexMaintenanceRegistry::OnVertexInserted(
    PropertyGraph& graph, timestamp_t ts, label_t label, vid_t vid,
    Allocator& alloc) {
  for (const auto& maintainer : OrderMaintainersForMutation(
           GetVertexMaintainersCached(label), true))
    maintainer->OnVertexInserted(graph, ts, label, vid, alloc);
}

void FillIndexMaintenanceRegistry::OnVertexDeleted(
    PropertyGraph& graph, timestamp_t ts, label_t label, vid_t vid,
    Allocator* alloc) {
  for (const auto& maintainer : OrderMaintainersForMutation(
           GetVertexMaintainersCached(label), false))
    maintainer->OnVertexDeleted(graph, ts, label, vid, alloc);
}

void FillIndexMaintenanceRegistry::rebuildMirrorPairsLocked() {
  using Table = std::tuple<label_t, label_t, label_t, bool>;
  using Step = std::tuple<std::set<label_t>, std::set<label_t>, std::vector<Table>>;
  auto signature = [](const PatternMaterializedIndex& index)
      -> std::optional<std::vector<Step>> {
    if (!index.source_runtime_) return {};
    const auto& r = *index.source_runtime_;
    if (r.node || r.derived || r.pairs.size() != 1 || r.countPath.size() != 3 ||
        !r.carrierCountNode || r.carrierAfterAggregate || !r.labelWeights.empty() ||
        r.columns.size() != (index.row_count_column_.empty() ? 1 : 2) ||
        *r.carrierCountNode >= r.nodeLabels.size()) return {};
    std::vector<Step> result;
    for (const auto& step : r.countPath) {
      const auto& rel = index.pattern_ir_.relsInfo.at(step.relation);
      if (rel.relType != common::QueryRelType::NON_RECURSIVE ||
          rel.edgeType == common::EdgeType::UNDIRECTED) return {};
      const bool outgoing = (step.from == rel.srcNodeIdx) ==
                            (rel.edgeType == common::EdgeType::OUTGOING);
      std::vector<Table> tables;
      for (const auto& table : r.hopTables.at(step.relation)) {
        const auto from = outgoing ? table.src_label : table.dst_label;
        const auto to = outgoing ? table.dst_label : table.src_label;
        if (r.nodeLabels.at(step.from).contains(from) &&
            r.nodeLabels.at(step.to).contains(to))
          tables.emplace_back(table.edge_label, from, to, outgoing);
      }
      if (tables.empty()) return {};
      std::sort(tables.begin(), tables.end());
      result.emplace_back(r.nodeLabels.at(step.from), r.nodeLabels.at(step.to),
                          std::move(tables));
    }
    return result;
  };
  for (auto& [name, index] : maintainers_by_index_) {
    index->mirror_producer_.reset();
    index->mirror_consumer_.reset();
  }
  for (auto& [name, consumer] : maintainers_by_index_) {
    const auto wanted = signature(*consumer);
    if (!wanted) continue;
    const auto& c = *consumer->source_runtime_;
    std::shared_ptr<PatternMaterializedIndex> match;
    for (const auto& [otherName, producer] : maintainers_by_index_) {
      if (producer == consumer || producer->target_name_ == consumer->target_name_) continue;
      const auto candidate = signature(*producer);
      if (!candidate || *candidate != *wanted) continue;
      const auto& p = *producer->source_runtime_;
      if (p.target != c.target || p.pairs != c.pairs ||
          producer->row_count_column_.empty() != consumer->row_count_column_.empty()) continue;
      const auto& narrow = c.nodeLabels[*c.carrierCountNode];
      const auto& broad = p.nodeLabels[*p.carrierCountNode];
      if (broad.size() <= narrow.size() ||
          !std::includes(broad.begin(), broad.end(), narrow.begin(), narrow.end())) continue;
      if (match) { match.reset(); break; }  // Ambiguous equivalence: retain independent maintenance.
      match = producer;
    }
    if (!match || !match->mirror_consumer_.expired()) continue;
    consumer->mirror_producer_ = match;
    match->mirror_consumer_ = consumer;
    if (neug::fill::env(neug::fill::Flag::FillMaintenanceProfile))
      LOG(INFO) << "CarrierMirrorPair producer=" << match->target_name_
                << " consumer=" << consumer->target_name_;
  }
}

void FillIndexMaintenanceRegistry::NotifyVertexMutation(PropertyGraph& graph,
                                                        timestamp_t ts,
                                                        label_t label,
                                                        vid_t vertex) {
  std::vector<std::shared_ptr<PatternMaterializedIndex>> items;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto& [name, index] : maintainers_by_index_)
      items.push_back(index);
  }
  for (const auto& index : items)
    if (index->source_runtime_)
      index->MarkSourceAffected(graph, ts, label, vertex);
}
bool FillIndexMaintenanceRegistry::OwnsVertexProperty(const Schema& schema,
                                                      label_t label,
                                                      int property) {
  std::lock_guard<std::mutex> lock(mutex_);
  ensurePopulatedLocked();
  for (const auto& [name, index] : maintainers_by_index_)
    if (index->OwnsVertexProperty(schema, label, property))
      return true;
  return false;
}
bool FillIndexMaintenanceRegistry::OwnsEdgeProperty(const Schema& schema,
                                                    label_t source,
                                                    label_t destination,
                                                    label_t edge,
                                                    int property) {
  std::lock_guard<std::mutex> lock(mutex_);
  ensurePopulatedLocked();
  for (const auto& [name, index] : maintainers_by_index_)
    if (index->OwnsEdgeProperty(schema, source, destination, edge, property))
      return true;
  return false;
}

}  // namespace neug
