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
// FILL maintenance: the API that storage and sessions use (registry, change
// subscriptions, writeback scope, timing). Maintainer classes:
// neug/fill/maintainers.h.
#pragma once
#include <set>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <string_view>
#include <tuple>
#include <type_traits>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include "absl/container/inlined_vector.h"
#include "neug/compiler/common/pattern_ir.h"
#include "neug/transaction/edge_change.h"
#include "neug/utils/allocators.h"
#include "neug/utils/api.h"
#include "neug/utils/property/property.h"
#include "neug/utils/property/types.h"

// Proto package `common` lives in the GLOBAL ::common namespace. Forward
// declare to keep the generated header out of this header; the maintainer's
// out-of-line destructor handles the incomplete type in the .cc.
namespace common {
class Expression;
}  // namespace common

namespace neug {

class PropertyGraph;
class QueryProcessor;
class Schema;
class UpdateTransaction;
struct GenericView;

namespace catalog {
class FillIndexAuxInfo;
class Catalog;
struct IndexColnumInfo;
}  // namespace catalog

namespace execution {
class ExprBase;
class BindedExprBase;
}  // namespace execution

namespace transaction {
class Transaction;
}  // namespace transaction

class FillIndexMaintenanceRegistry;
class IGraphPlanner;

enum class FillWritebackKind : uint8_t { Insert, Delete, SourceRefresh };

// Inclusive writeback span for one timed maintainer callback or source refresh.
// Physical writes add their duration to every active scope, including a parent
// whose callback causes a cascading maintainer write.
class FillWritebackScope {
 public:
  FillWritebackScope(FillIndexMaintenanceRegistry* registry,
                     const std::string& target, FillWritebackKind kind);
  ~FillWritebackScope();
  FillWritebackScope(const FillWritebackScope&) = delete;
  FillWritebackScope& operator=(const FillWritebackScope&) = delete;
  static bool Active();
  static void RecordPhysicalWrite(int64_t elapsed_ns);
  static void MarkUncoveredWrite();

 private:
  FillIndexMaintenanceRegistry* registry_;
  const std::string& target_;
  FillWritebackKind kind_;
  int64_t elapsed_ns_ = 0;
  uint64_t writes_ = 0;
  bool complete_ = true;
};

template <typename Action>
decltype(auto) MeasureFillPhysicalWrite(Action&& action) {
  if (!FillWritebackScope::Active())
    return action();
  const auto started = std::chrono::steady_clock::now();
  try {
    if constexpr (std::is_void_v<std::invoke_result_t<Action&>>) {
      action();
      FillWritebackScope::RecordPhysicalWrite(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - started)
              .count());
    } else {
      auto result = action();
      FillWritebackScope::RecordPhysicalWrite(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - started)
              .count());
      return result;
    }
  } catch (...) {
    FillWritebackScope::MarkUncoveredWrite();
    throw;
  }
}

// Sentinel: source property is the vertex OID (primary key).
constexpr int kSourcePropIsOid = -1;

// A single edge hop in a resolved linear pattern chain.
struct FillPathHop {
  label_t src_vertex_label;  // Schema vertex label of source
  label_t dst_vertex_label;  // Schema vertex label of destination
  label_t edge_label;        // Schema edge label
  bool is_outgoing;  // true: pattern direction matches storage direction
};

// A concrete physical edge sub-table watched by a FILL maintainer.  NeuG edge
// labels are relation groups and may contain several (src_label, dst_label)
// tables, so edge_label alone is not precise enough for sub-table FILLs.
struct EdgeTableSubscription {
  label_t edge_label;
  label_t src_label;
  label_t dst_label;

  bool operator==(const EdgeTableSubscription& other) const {
    return edge_label == other.edge_label && src_label == other.src_label &&
           dst_label == other.dst_label;
  }
};

// A staged materialization preserves ordered OPTIONAL/aggregation boundaries.
// Until those stages have an incremental algorithm, prevent changes to its
// actual sources instead of exposing a stale READY index. Unrelated tables and
// properties, including other FILL output columns, remain writable.
struct StagedFillDependencies {
  std::unordered_set<label_t> vertex_labels;
  std::vector<EdgeTableSubscription> edge_tables;
  std::vector<std::pair<label_t, int>> vertex_properties;
  std::vector<std::pair<EdgeTableSubscription, int>> edge_properties;
};

class PatternMaterializedIndex;

// ---------------------------------------------------------------------------
// Helper: create and register maintainers for all FILL indexes in the
// catalog (vertex-pushdown, aggregate, variadic-rel, etc.).
// Call this after FILL DDL execution to enable incremental maintenance.
// ---------------------------------------------------------------------------
void RegisterFillIndexMaintainers(const catalog::Catalog& catalog,
                                  const Schema& schema, PropertyGraph& graph,
                                  transaction::Transaction* txn,
                                  FillIndexMaintenanceRegistry& registry,
                                  size_t max_maintenance_workers = 1,
                                  IGraphPlanner* planner = nullptr);

// ---------------------------------------------------------------------------
// Maintenance-time accounting (benchmark instrumentation).
//
// The notify dispatchers (UpdateTransaction / StorageAPUpdateInterface)
// measure wall time around the maintainer-callback loop and accumulate it
// into the registry, so benchmarks can read the time spent in incremental
// index maintenance alone — excluding the DML itself — and compare it with
// the FILL build time.
// ---------------------------------------------------------------------------
struct FillMaintenanceTiming {
  int64_t insert_ns = 0;  // ns spent in insert-side maintainer callbacks
  int64_t delete_ns = 0;  // ns spent in delete-side maintainer callbacks
  // Storage-call elapsed time for materialized writes. Parallel column batches
  // include their validation/read phase and are a conservative upper bound.
  int64_t insert_writeback_ns = 0;
  int64_t delete_writeback_ns = 0;
  int64_t source_refresh_writeback_ns = 0;
  uint64_t writeback_calls = 0;
  bool writeback_complete = true;
  int64_t insert_events = 0;  // insert dispatch events (single-edge or batch)
  int64_t delete_events = 0;  // delete dispatch events (single-edge or batch)
  int64_t source_refresh_ns = 0;
  int64_t source_refreshes = 0;
  int64_t source_full_refreshes = 0;
  int64_t source_initialization_reuses = 0;
  int64_t source_keys_evaluated = 0;
  int64_t source_rows_evaluated = 0;
  int64_t anchored_degree_batches = 0;
  int64_t anchored_aggregate_batches = 0;
  int64_t anchored_derivation_batches = 0;
  int64_t legacy_batches = 0;
  int64_t affected_anchor_recompute_batches = 0;
  int64_t target_edge_initialize_batches = 0;
  int64_t target_edge_remove_batches = 0;
  int64_t carrier_count_delta_batches = 0;
  int64_t carrier_count_recompute_batches = 0;
  int64_t recursive_distinct_batches = 0;
  int64_t factorized_two_hop_batches = 0;
  int64_t unique_walk_batches = 0;
  int64_t endpoint_pair_batches = 0;
  int64_t shared_neighbor_min_batches = 0;
  int64_t forest_root_entry_reads = 0;
  int64_t forest_root_base_reads = 0;
  int64_t reply_tree_count_batches = 0;
  int64_t path_input_edges = 0;
  int64_t path_output_rows = 0;
  int64_t generic_extremum_batches = 0;
};

// ---------------------------------------------------------------------------
// Registry: maps Schema edge labels → maintainers watching those edges.
//
// Thread safety: All public methods are internally serialized by a mutex.
// GetMaintainers / GetMaintainersCached return a VALUE (copy of the shared_ptr
// vector) so callers can iterate safely after the lock is released.
//
// Register() is NOT mutex-protected and must only be called from within the
// PopulateFn callback (which is invoked under the internal mutex).
// ---------------------------------------------------------------------------
class FillIndexMaintenanceRegistry {
 public:
  // Callback type for population of the registry from the catalog.
  // The callback runs under the internal mutex.
  using PopulateFn = std::function<void(FillIndexMaintenanceRegistry&)>;

  // Set a callback that populates this registry from the catalog.
  // Existing entries are invalidated; call Rebuild() to populate immediately.
  void SetPopulateCallback(PopulateFn fn);
  void RefreshSourceQueries(PropertyGraph&, timestamp_t, Allocator&,
                            UpdateTransaction* = nullptr, bool force = false);
  void InvalidateSourceQueries();
  bool HasSourceIndexes();

  // Register a maintainer under its exact catalog entry name. Called from
  // within PopulateFn — NOT
  // mutex-protected. Callers outside the populate callback must hold the
  // internal mutex explicitly (there are none in the current codebase).
  void Register(const std::string& indexName,
                std::shared_ptr<PatternMaterializedIndex> maintainer,
                // OID and catalog generation timestamp. Omitting this proof
                // keeps externally registered maintainers ineligible for reuse.
                std::optional<std::pair<uint64_t, uint64_t>> catalogIdentity =
                    std::nullopt);

  // Called under the populate lock, just like Register().
  void RegisterStaged(const std::string& indexName,
                      StagedFillDependencies dependencies);
  // Cached checks: startup/FILL/schema refresh populates these before DML.
  // A negative property id denotes a topology/schema mutation.
  void AssertStagedVertexMutationAllowed(label_t label,
                                         int property_id = -1) const;
  void AssertStagedEdgeMutationAllowed(label_t edge_label, label_t src_label,
                                       label_t dst_label,
                                       int property_id = -1) const;
  void AssertStagedVertexPropertyAllowed(const Schema& schema, label_t label,
                                         const std::string& property) const;
  void AssertStagedEdgePropertyAllowed(const Schema& schema, label_t edge_label,
                                       label_t src_label, label_t dst_label,
                                       const std::string& property) const;

  // Synchronously remove one catalog index's maintainer from every edge-table
  // and vertex-property subscription. Thread-safe. Returns false when the
  // index was not registered in memory.
  bool Unregister(const std::string& indexName);

  // Drop all registered maintainers and mark for re-population on next use
  // (e.g. after FILL DDL creates new indexes).  Thread-safe.
  void Clear();

  // Eagerly rebuild subscriptions from the catalog while outside execution
  // locks. AP DELETE uses GetMaintainersCached(), which cannot populate while
  // holding the graph/planner locks. Call after startup and FILL/schema DDL
  // so a first DELETE sees all registered definitions, including after reopen.
  void ScheduleRefresh();

  // Compatibility entry point for callers that explicitly rebuild
  // subscriptions.
  void Rebuild() { ScheduleRefresh(); }

  // (Legacy alias kept for external callers.)
  void Refresh() { Rebuild(); }

  // Incremental refresh: call the populate callback to pick up newly-created
  // indexes from the catalog. Already-registered indexes are skipped.
  // Thread-safe.
  void RefreshNew();

  // Track which catalog index entries have already been registered.
  bool IsIndexRegistered(const std::string& indexName) const {
    return registered_index_names_.count(indexName) > 0;
  }
  void MarkIndexRegistered(const std::string& indexName) {
    registered_index_names_.insert(indexName);
  }
  // Called while the populate callback holds mutex_. Once a target has been
  // materialized over a non-forest base graph, retain source maintenance for
  // later FILL generations in this database session. A temporary deletion
  // must not switch it back to the forest strategy before reinsertion.
  bool RememberNonForestTarget(label_t target, bool observed) {
    if (observed)
      nonforest_variadic_targets_.insert(target);
    return nonforest_variadic_targets_.count(target) != 0;
  }

  // Return exact physical-table subscribers for this edge event.
  // Auto-populates from catalog if needed. Thread-safe.
  std::vector<std::shared_ptr<PatternMaterializedIndex>> GetMaintainers(
      label_t edge_label, label_t src_label, label_t dst_label);

  // Return a snapshot WITHOUT triggering population from catalog.
  // Use this in contexts where catalog access would deadlock (e.g. delete
  // plan). Thread-safe.
  std::vector<std::shared_ptr<PatternMaterializedIndex>> GetMaintainersCached(
      label_t edge_label, label_t src_label, label_t dst_label);

  // Topologically order callbacks that are reached by the same mutation.
  // INSERT evaluates consumers before derived-edge producers; DELETE uses the
  // opposite order. This is the sequential-delta ordering that counts an
  // event affecting multiple levels of one pattern exactly once.
  std::vector<std::shared_ptr<PatternMaterializedIndex>>
  OrderMaintainersForMutation(
      const std::vector<std::shared_ptr<PatternMaterializedIndex>>& maintainers,
      bool is_insert) const;

  // Delete source tables before their materialized carriers during a vertex
  // cascade. Uses the current registry snapshot without catalog access.
  std::vector<EdgeTableSubscription> OrderEdgeTablesForDeletion(
      const std::vector<EdgeTableSubscription>& tables) const;

  // Apply an embedded batch edge mutation and synchronously propagate it to
  // every dependent FILL maintainer. Downstream maintainers write their own
  // derived batches through the same gateway, producing a general cascade.
  // Delete callbacks run before the physical delete so they can still match
  // the old graph; insert callbacks run after the physical insert so they can
  // match the new graph. These methods intentionally use cached subscribers:
  // the outer DML has already populated the registry, and a nested catalog
  // refresh would be re-entrant.
  void CascadeBatchAddEdges(
      PropertyGraph& graph, timestamp_t ts, label_t src_label,
      label_t dst_label, label_t edge_label,
      const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>& edges,
      Allocator& alloc);
  void CascadeBatchDeleteEdges(
      PropertyGraph& graph, timestamp_t ts, label_t src_label,
      label_t dst_label, label_t edge_label,
      const std::vector<std::tuple<vid_t, vid_t>>& edges,
      Allocator* alloc = nullptr);

  void NotifyVertexMutation(PropertyGraph& graph, timestamp_t ts, label_t label,
                            vid_t vertex);
  bool OwnsVertexProperty(const Schema& schema, label_t label, int property);
  bool OwnsEdgeProperty(const Schema& schema, label_t source,
                        label_t destination, label_t edge, int property);
  bool empty() const;

  // Return a snapshot of maintainers watching a specific vertex property.
  // Thread-safe — returns by value.
  std::vector<std::shared_ptr<PatternMaterializedIndex>>
  GetVertexPropMaintainers(label_t vertex_label, int prop_id);

  // Cached lifecycle subscriptions; outer DML refreshes the catalog before
  // graph mutation, so cascading callbacks never re-enter catalog locks.
  std::vector<std::shared_ptr<PatternMaterializedIndex>>
  GetVertexMaintainersCached(label_t vertex_label);
  void OnVertexInserted(UpdateTransaction& txn, label_t label, vid_t vid);
  void OnVertexDeleted(UpdateTransaction& txn, label_t label, vid_t vid);
  void OnVertexInserted(PropertyGraph& graph, timestamp_t ts, label_t label,
                        vid_t vid, Allocator& alloc);
  void OnVertexDeleted(PropertyGraph& graph, timestamp_t ts, label_t label,
                       vid_t vid, Allocator* alloc = nullptr);

  // ---- Maintenance timing (benchmark instrumentation) ----
  // Accumulate nanoseconds spent inside one maintainer callback. target_name
  // identifies exactly one FILL materialization. Thread-safe.
  void RecordMaintenanceTime(const std::string& target_name, bool is_insert,
                             int64_t elapsed_ns);
  void RecordMaterializationWriteback(const std::string& target_name,
                                      FillWritebackKind kind,
                                      int64_t elapsed_ns, uint64_t writes,
                                      bool complete);
  // Observations of paths actually consumed by NODE maintenance. Failed
  // pipeline attempts are not counted as successful execution paths.
  void RecordSourceScope(const std::string&, bool, size_t, size_t);
  void RecordSourceRefreshTime(const std::string&, int64_t);
  FillMaintenanceTiming GetMaintenanceTimingForIndex(const std::string&) const;
  void RecordMaintenancePath(const std::string& target_name,
                             const std::string& path, size_t input_edges,
                             size_t output_rows);
  void RecordForestRootLookup(const std::string& target_name,
                              size_t entry_reads, size_t base_reads);

  // Snapshot of the accumulated timing counters.
  FillMaintenanceTiming GetMaintenanceTiming() const;

  // Snapshot timing for exactly one FILL materialization target.
  FillMaintenanceTiming GetMaintenanceTiming(
      const std::string& target_name) const;

  // Zero all timing counters. Call before a measured DML phase.
  void ResetMaintenanceTiming();

 private:
  friend class QueryProcessor;
  // The caller must hold the exclusive graph/schema lock and prove that the
  // completed statement was pure schema DDL, with no DML, FILL, procedure or
  // transaction effect. No other Rebuild/Refresh/reopen path opts into reuse.
  void RebuildPreservingCleanSourceInitialization();
  void rebuild(bool preserve_clean_source_initialization);
  void RecordSourceInitializationReuse(const std::string& target);
  void registerSubscriptionsLocked(
      const std::shared_ptr<PatternMaterializedIndex>& maintainer);
  void rebuildSubscriptionsLocked();
  void rebuildMirrorPairsLocked();

  // Must be called with mutex_ held. Runs populateFn_ if registry is empty.
  void ensurePopulatedLocked();

  mutable std::mutex mutex_;
  std::unordered_map<
      label_t,
      std::unordered_map<
          label_t, std::unordered_map<label_t, std::vector<std::shared_ptr<
                                                   PatternMaterializedIndex>>>>>
      edge_table_maintainers_;
  PopulateFn populateFn_;
  // Set to true once populateFn_ has been called (even if the result was
  // empty). Prevents checking the catalog on every DML when there are 0
  // entries.
  bool checked_{false};
  // Deferred refresh flag retained for the lazy-population implementation;
  // ScheduleRefresh() currently refreshes eagerly and clears this flag.
  bool needs_refresh_{false};

  // Track which catalog index entries have been registered, so incremental
  // RefreshNew() only creates maintainers for newly-added indexes.
  std::unordered_set<std::string> registered_index_names_;
  std::unordered_set<label_t> nonforest_variadic_targets_;
  std::unordered_map<std::string, std::shared_ptr<PatternMaterializedIndex>>
      maintainers_by_index_;
  std::unordered_map<std::string, StagedFillDependencies> staged_dependencies_;
  std::atomic<bool> has_staged_dependencies_{false};

  // Vertex-property-based index: (vertex_label, property_id) → maintainers.
  // Populated during Register() when a maintainer reports watched vertex
  // properties via watched_vertex_properties() (Issue 8).
  std::unordered_map<
      label_t, std::unordered_map<
                   int, std::vector<std::shared_ptr<PatternMaterializedIndex>>>>
      vertex_prop_maintainers_;

  // Accumulated maintainer-callback wall time and dispatch counts, keyed by
  // insert vs delete (benchmark instrumentation; see FillMaintenanceTiming).
  std::atomic<int64_t> maint_insert_ns_{0};
  std::atomic<int64_t> maint_delete_ns_{0};
  std::atomic<int64_t> maint_insert_events_{0};
  std::atomic<int64_t> maint_delete_events_{0};
  mutable std::mutex timing_mutex_;
  std::unordered_map<std::string, FillMaintenanceTiming> timing_by_target_;
};

}  // namespace neug
