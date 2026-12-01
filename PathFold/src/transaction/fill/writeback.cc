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
// FillIndexMaintenanceRegistry — maintenance timing (benchmark instrumentation)
// ---------------------------------------------------------------------------

static std::string timingTarget(std::string name) {
  name.erase(std::remove_if(name.begin(),name.end(),[](unsigned char c){return std::isspace(c);}),name.end());
  std::transform(name.begin(),name.end(),name.begin(),[](unsigned char c){return std::toupper(c);});
  return name;
}
namespace {


thread_local std::vector<FillWritebackScope*> active_writeback_scopes;
}  // namespace


FillWritebackScope::FillWritebackScope(FillIndexMaintenanceRegistry* registry,
                                       const std::string& target,
                                       FillWritebackKind kind)
    : registry_(
          registry && neug::fill::env(neug::fill::Flag::IncWritebackProfile) &&
                  std::string_view(neug::fill::env(
                      neug::fill::Flag::IncWritebackProfile)) == "1"
              ? registry
              : nullptr),
      target_(target),
      kind_(kind) {
  if (registry_) active_writeback_scopes.push_back(this);
}

FillWritebackScope::~FillWritebackScope() {
  if (!registry_) return;
  CHECK(!active_writeback_scopes.empty() && active_writeback_scopes.back() == this);
  active_writeback_scopes.pop_back();
  registry_->RecordMaterializationWriteback(target_, kind_, elapsed_ns_, writes_,
                                           complete_);
}

bool FillWritebackScope::Active() {
  return !active_writeback_scopes.empty();
}

void FillWritebackScope::MarkUncoveredWrite() {
  for (auto* scope : active_writeback_scopes) scope->complete_ = false;
}

void FillWritebackScope::RecordPhysicalWrite(int64_t elapsed_ns) {
  if (elapsed_ns < 0 || active_writeback_scopes.empty()) return;
  // An index can recursively notify itself. Count each physical write only
  // once for a target, while still charging it to distinct parent targets.
  for (size_t i = 0; i < active_writeback_scopes.size(); ++i) {
    auto* scope = active_writeback_scopes[i];
    bool already_counted = false;
    for (size_t prior = 0; prior < i; ++prior) {
      auto* previous = active_writeback_scopes[prior];
      if (previous->registry_ == scope->registry_ &&
          previous->target_ == scope->target_) {
        already_counted = true;
        break;
      }
    }
    if (!already_counted) {
      scope->elapsed_ns_ += elapsed_ns;
      ++scope->writes_;
    }
  }
}

void FillIndexMaintenanceRegistry::RecordMaterializationWriteback(
    const std::string& target_name, FillWritebackKind kind, int64_t elapsed_ns,
    uint64_t writes, bool complete) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  auto& timing = timing_by_target_[timingTarget(target_name)];
  switch (kind) {
    case FillWritebackKind::Insert:
      timing.insert_writeback_ns += elapsed_ns;
      break;
    case FillWritebackKind::Delete:
      timing.delete_writeback_ns += elapsed_ns;
      break;
    case FillWritebackKind::SourceRefresh:
      timing.source_refresh_writeback_ns += elapsed_ns;
      break;
  }
  timing.writeback_calls += writes;
  timing.writeback_complete &= complete;
}

void FillIndexMaintenanceRegistry::RecordSourceScope(const std::string& target,
                                                     bool full, size_t keys,
                                                     size_t rows) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  auto& record = timing_by_target_[timingTarget(target)];
  record.source_full_refreshes += full;
  record.source_keys_evaluated += keys;
  record.source_rows_evaluated += rows;
}

void FillIndexMaintenanceRegistry::RecordSourceRefreshTime(
    const std::string& target_name, int64_t elapsed_ns) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  auto& timing=timing_by_target_[timingTarget(target_name)];
  timing.source_refresh_ns+=elapsed_ns;
  ++timing.source_refreshes;
}

void FillIndexMaintenanceRegistry::RecordSourceInitializationReuse(
    const std::string& target) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  ++timing_by_target_[timingTarget(target)].source_initialization_reuses;
}

void FillIndexMaintenanceRegistry::RecordMaintenanceTime(
    const std::string& target_name, bool is_insert, int64_t elapsed_ns) {
  // Relaxed atomics: no ordering needed with any other registry state, the
  // counters are pure accumulators read by benchmarks after the DML completes.
  if (is_insert) {
    maint_insert_ns_.fetch_add(elapsed_ns, std::memory_order_relaxed);
    maint_insert_events_.fetch_add(1, std::memory_order_relaxed);
  } else {
    maint_delete_ns_.fetch_add(elapsed_ns, std::memory_order_relaxed);
    maint_delete_events_.fetch_add(1, std::memory_order_relaxed);
  }
  std::lock_guard<std::mutex> lg(timing_mutex_);
  auto& target = timing_by_target_[timingTarget(target_name)];
  if (is_insert) {
    target.insert_ns += elapsed_ns;
    target.insert_events += 1;
  } else {
    target.delete_ns += elapsed_ns;
    target.delete_events += 1;
  }
}

void FillIndexMaintenanceRegistry::RecordMaintenancePath(
    const std::string& target_name, const std::string& path,
    size_t input_edges, size_t output_rows) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  auto& stats = timing_by_target_[timingTarget(target_name)];
  if (path == "anchored_degree") ++stats.anchored_degree_batches;
  else if (path == "anchored_aggregate") ++stats.anchored_aggregate_batches;
  else if (path == "anchored_derivation") ++stats.anchored_derivation_batches;
  else if (path == "legacy") ++stats.legacy_batches;
  else if (path == "affected_anchor_recompute") ++stats.affected_anchor_recompute_batches;
  else if (path == "target_edge_initialize") ++stats.target_edge_initialize_batches;
  else if (path == "target_edge_remove") ++stats.target_edge_remove_batches;
  else if (path == "carrier_count_delta") ++stats.carrier_count_delta_batches;
  else if (path == "carrier_count_recompute") ++stats.carrier_count_recompute_batches;
  else if (path == "recursive_distinct") ++stats.recursive_distinct_batches;
  else if (path == "factorized_two_hop") ++stats.factorized_two_hop_batches;
  else if (path == "unique_walk") ++stats.unique_walk_batches;
  else if (path == "endpoint_pair") ++stats.endpoint_pair_batches;
  else if (path == "shared_neighbor_min") ++stats.shared_neighbor_min_batches;
  else if (path == "reply_tree_count") ++stats.reply_tree_count_batches;
  else if (path == "generic_extremum") ++stats.generic_extremum_batches;
  stats.path_input_edges += input_edges;
  stats.path_output_rows += output_rows;
}

void FillIndexMaintenanceRegistry::RecordForestRootLookup(
    const std::string& target_name, size_t entry_reads, size_t base_reads) {
  std::lock_guard<std::mutex> guard(timing_mutex_);
  auto& stats = timing_by_target_[timingTarget(target_name)];
  stats.forest_root_entry_reads += entry_reads;
  stats.forest_root_base_reads += base_reads;
}

FillMaintenanceTiming FillIndexMaintenanceRegistry::GetMaintenanceTiming()
    const {
  FillMaintenanceTiming t;
  t.insert_ns = maint_insert_ns_.load(std::memory_order_relaxed);
  t.delete_ns = maint_delete_ns_.load(std::memory_order_relaxed);
  t.insert_events = maint_insert_events_.load(std::memory_order_relaxed);
  t.delete_events = maint_delete_events_.load(std::memory_order_relaxed);
  std::lock_guard<std::mutex> guard(timing_mutex_);
  for (const auto& [name, timing] : timing_by_target_) {
    t.insert_writeback_ns += timing.insert_writeback_ns;
    t.delete_writeback_ns += timing.delete_writeback_ns;
    t.source_refresh_writeback_ns += timing.source_refresh_writeback_ns;
    t.writeback_calls += timing.writeback_calls;
    t.writeback_complete &= timing.writeback_complete;
    t.source_refresh_ns += timing.source_refresh_ns;
    t.source_refreshes += timing.source_refreshes;
    t.source_full_refreshes += timing.source_full_refreshes;
    t.source_initialization_reuses += timing.source_initialization_reuses;
    t.source_keys_evaluated += timing.source_keys_evaluated;
    t.source_rows_evaluated += timing.source_rows_evaluated;
    t.carrier_count_delta_batches += timing.carrier_count_delta_batches;
    t.carrier_count_recompute_batches += timing.carrier_count_recompute_batches;
    t.recursive_distinct_batches += timing.recursive_distinct_batches;
    t.factorized_two_hop_batches += timing.factorized_two_hop_batches;
    t.unique_walk_batches += timing.unique_walk_batches;
    t.endpoint_pair_batches += timing.endpoint_pair_batches;
    t.shared_neighbor_min_batches += timing.shared_neighbor_min_batches;
    t.forest_root_entry_reads += timing.forest_root_entry_reads;
    t.forest_root_base_reads += timing.forest_root_base_reads;
    t.reply_tree_count_batches += timing.reply_tree_count_batches;
    t.generic_extremum_batches += timing.generic_extremum_batches;
  }
  return t;
}

FillMaintenanceTiming FillIndexMaintenanceRegistry::GetMaintenanceTiming(
    const std::string& target_name) const {
  auto canonical_target = target_name;
  canonical_target.erase(
      std::remove_if(canonical_target.begin(), canonical_target.end(),
                     [](unsigned char c) { return std::isspace(c); }),
      canonical_target.end());
  std::transform(canonical_target.begin(), canonical_target.end(),
                 canonical_target.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  std::lock_guard<std::mutex> lg(timing_mutex_);
  auto it = timing_by_target_.find(canonical_target);
  return it == timing_by_target_.end() ? FillMaintenanceTiming{} : it->second;
}

FillMaintenanceTiming
FillIndexMaintenanceRegistry::GetMaintenanceTimingForIndex(
    const std::string& name) const {
  std::shared_ptr<PatternMaterializedIndex> index;
  {
    std::lock_guard<std::mutex> guard(mutex_);
    auto found = maintainers_by_index_.find(name);
    if (found == maintainers_by_index_.end())
      THROW_RUNTIME_ERROR("Unregistered maintenance index: " + name);
    index = found->second;
  }
  return GetMaintenanceTiming(index->target_name());
}

void FillIndexMaintenanceRegistry::ResetMaintenanceTiming() {
  maint_insert_ns_.store(0, std::memory_order_relaxed);
  maint_delete_ns_.store(0, std::memory_order_relaxed);
  maint_insert_events_.store(0, std::memory_order_relaxed);
  maint_delete_events_.store(0, std::memory_order_relaxed);
  std::lock_guard<std::mutex> lg(timing_mutex_);
  timing_by_target_.clear();
}

bool PatternMaterializedIndex::wrapsNodeAggregate(int propertyId) const {
  for (const auto& column : aggregate_columns_) {
    if (column.targetPropId == propertyId)
      return column.wrapsSignedArithmetic;
  }
  return false;
}

bool PatternMaterializedIndex::wrapsRelAggregate(
    std::string_view propertyName) const {
  for (const auto& column : aggregate_columns_) {
    if (column.targetPropName == propertyName)
      return column.wrapsSignedArithmetic;
  }
  return false;
}

bool PatternMaterializedIndex::StartsNewNodeAggregateGroup(
    PropertyGraph& graph, vid_t anchor, const Property& rowCountDelta,
    int64_t sign) const {
  if (!row_count_column_index_ || rowCountDelta.type() == DataTypeId::kEmpty ||
      sign * rowCountDelta.as_int64() <= 0) {
    return false;
  }
  const auto& rowCount = aggregate_columns_[*row_count_column_index_];
  auto column =
      graph.GetVertexPropertyColumn(anchor_label_, rowCount.targetPropId);
  const Property current = column ? column->get_prop(anchor) : Property();
  return current.type() == DataTypeId::kEmpty || IsNumericZero(current);
}

void PatternMaterializedIndex::FlushAggregatedNodeWriteback(
    PropertyGraph& graph, timestamp_t ts,
    const std::vector<AggregatedTargetRow>& rows, int64_t sign,
    UpdateTransaction* txn) {
  if (rows.empty()) {
    return;
  }
  const bool profile = FillMaintenanceProfileEnabled();
  const auto writeback_start = profile
                                   ? std::chrono::steady_clock::now()
                                   : std::chrono::steady_clock::time_point{};
  constexpr size_t kMinRowsPerThread = 4096;
  const size_t threadCount = std::min<size_t>(
      max_maintenance_workers_,
      (rows.size() + kMinRowsPerThread - 1) / kMinRowsPerThread);
  std::vector<std::shared_ptr<ColumnBase>> targetColumns(
      aggregate_columns_.size());
  for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
    const auto& col = aggregate_columns_[ci];
    if (col.targetPropId >= 0) {
      targetColumns[ci] =
          graph.GetVertexPropertyColumn(anchor_label_, col.targetPropId);
    }
  }

  std::vector<uint8_t> startsNewGroup(rows.size(), 0);
  if (row_count_column_index_) {
    const auto& rowCountColumn = targetColumns[*row_count_column_index_];
    for (size_t i = 0; i < rows.size(); ++i) {
      const auto& row = rows[i];
      if (row.anchorSrc != kInvalidVid &&
          *row_count_column_index_ < row.columnContribs.size()) {
        const auto& delta = row.columnContribs[*row_count_column_index_];
        if (delta.type() != DataTypeId::kEmpty && sign * delta.as_int64() > 0) {
          const auto current = rowCountColumn
                                   ? rowCountColumn->get_prop(row.anchorSrc)
                                   : Property();
          startsNewGroup[i] =
              current.type() == DataTypeId::kEmpty || IsNumericZero(current);
        }
      }
    }
  }

  // COUNT has no nullable arithmetic or finalizers. Stage checked native
  // values once and publish only after every column passes validation. The
  // transaction path retains its normal WAL/property-notification writeback.
  if (std::all_of(aggregate_columns_.begin(), aggregate_columns_.end(),
                  [](const auto& column) {
                    return column.funcType == AggregateFuncType::kCount &&
                           column.targetType == DataTypeId::kInt64 &&
                           column.targetPropId >= 0 && !column.isFinalizer;
                  })) {
    std::vector<LongColumn*> columns;
    for (const auto& column : targetColumns)
      columns.push_back(dynamic_cast<LongColumn*>(column.get()));
    if (std::all_of(columns.begin(), columns.end(),
                    [](auto* c) { return c; })) {
      std::vector<std::vector<std::pair<vid_t, int64_t>>> updates(
          columns.size());
      for (size_t ci = 0; ci < columns.size(); ++ci) {
        auto& values = updates[ci];
        values.reserve(rows.size());
        for (size_t i = 0; i < rows.size(); ++i) {
          const auto& row = rows[i];
          if (row.anchorSrc == kInvalidVid)
            continue;
          const auto& delta = row.columnContribs[ci];
          if (delta.type() == DataTypeId::kEmpty && !startsNewGroup[i])
            continue;
          const auto old =
              startsNewGroup[i] ? 0 : columns[ci]->get_view(row.anchorSrc);
          const __int128 next =
              static_cast<__int128>(old) +
              static_cast<__int128>(sign) *
                  (delta.type() == DataTypeId::kEmpty ? 0 : delta.as_int64());
          if (next < 0)
            THROW_RUNTIME_ERROR("FILL aggregate count underflow");
          if (next > std::numeric_limits<int64_t>::max())
            THROW_RUNTIME_ERROR(
                "Integer overflow in FILL aggregate maintenance");
          values.emplace_back(row.anchorSrc, static_cast<int64_t>(next));
        }
      }
      size_t writes = 0;
      for (size_t ci = 0; ci < columns.size(); ++ci) {
        if (txn) {
          std::vector<std::pair<vid_t, Property>> values;
          values.reserve(updates[ci].size());
          for (const auto& [vertex, value] : updates[ci])
            values.emplace_back(vertex, Property::from_int64(value));
          // Small author domains do not amortize a second thread launch.
          const size_t workers =
              values.size() < 16384 ? 1 : max_maintenance_workers_;
          if (!txn->UpdateVertexPropertyBatch(
                  anchor_label_, aggregate_columns_[ci].targetPropId, values,
                  workers))
            THROW_RUNTIME_ERROR("FILL count property batch update failed");
        } else {
          for (const auto& [vertex, value] : updates[ci])
            MeasureFillPhysicalWrite([&] {
              columns[ci]->set_value(vertex, value);
            });
        }
        writes += updates[ci].size();
      }
      if (profile) {
        const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                            std::chrono::steady_clock::now() - writeback_start)
                            .count();
        g_fill_maintenance_profile.writeback_ns.fetch_add(
            ns, std::memory_order_relaxed);
        g_fill_maintenance_profile.writeback_writes.fetch_add(
            writes, std::memory_order_relaxed);
        LOG(INFO) << "FillMaintenanceProfile[" << target_name_
                  << "] count_writeback_ns=" << ns << " rows=" << rows.size();
      }
      return;
    }
  }

  if (row_count_column_.empty() && aggregate_columns_.size() == 1 &&
      aggregate_columns_[0].targetPropId >= 0 &&
      aggregate_columns_[0].wrapsSignedArithmetic &&
      aggregate_columns_[0].targetType == DataTypeId::kInt64) {
    const auto& col = aggregate_columns_[0];
    auto* colBase = targetColumns[0].get();
    auto* int64Column = dynamic_cast<LongColumn*>(colBase);
    if (txn == nullptr && int64Column != nullptr) {
      std::vector<std::vector<std::pair<vid_t, int64_t>>> local(threadCount);
      auto runSlice = [&](size_t w) {
        const size_t begin = rows.size() * w / threadCount;
        const size_t end = rows.size() * (w + 1) / threadCount;
        auto& values = local[w];
        values.reserve(end - begin);
        for (size_t i = begin; i < end; ++i) {
          const auto& row = rows[i];
          if (row.anchorSrc == kInvalidVid || row.columnContribs.empty()) {
            continue;
          }
          const auto& contrib = row.columnContribs[0];
          if (contrib.type() != DataTypeId::kInt64) {
            continue;
          }
          values.emplace_back(
              row.anchorSrc,
              numeric::wrapAdd(int64Column->get_view(row.anchorSrc),
                               numeric::wrapMul(sign, contrib.as_int64())));
        }
      };
      std::vector<std::thread> workers;
      workers.reserve(threadCount - 1);
      for (size_t w = 1; w < threadCount; ++w) {
        workers.emplace_back(runSlice, w);
      }
      runSlice(0);
      for (auto& worker : workers) {
        worker.join();
      }

      uint64_t writebackWrites = 0;
      for (auto& values : local) {
        writebackWrites += values.size();
        for (const auto& [vid, value] : values) {
          MeasureFillPhysicalWrite([&] {
            int64Column->set_value(vid, value);
          });
        }
      }
      if (profile) {
        const auto writeback_ns =
            std::chrono::duration_cast<std::chrono::nanoseconds>(
                std::chrono::steady_clock::now() - writeback_start)
                .count();
        g_fill_maintenance_profile.writeback_ns.fetch_add(
            writeback_ns, std::memory_order_relaxed);
        g_fill_maintenance_profile.writeback_writes.fetch_add(
            writebackWrites, std::memory_order_relaxed);
        LOG(INFO) << "FillMaintenanceProfile[" << target_name_
                  << "] batch: match_ns="
                  << g_fill_maintenance_profile.match_ns.load(
                         std::memory_order_relaxed)
                  << " writeback_ns="
                  << g_fill_maintenance_profile.writeback_ns.load(
                         std::memory_order_relaxed)
                  << " merge_ns="
                  << g_fill_maintenance_profile.merge_ns.load(
                         std::memory_order_relaxed)
                  << " count_ns="
                  << g_fill_maintenance_profile.count_ns.load(
                         std::memory_order_relaxed)
                  << " batches="
                  << g_fill_maintenance_profile.batches.load(
                         std::memory_order_relaxed)
                  << " pipeline_rows="
                  << g_fill_maintenance_profile.pipeline_rows.load(
                         std::memory_order_relaxed)
                  << " writeback_writes="
                  << g_fill_maintenance_profile.writeback_writes.load(
                         std::memory_order_relaxed);
      }
      return;
    }

    std::vector<std::vector<std::pair<vid_t, Property>>> local(threadCount);
    auto runSlice = [&](size_t w) {
      const size_t begin = rows.size() * w / threadCount;
      const size_t end = rows.size() * (w + 1) / threadCount;
      auto& values = local[w];
      values.reserve(end - begin);
      for (size_t i = begin; i < end; ++i) {
        const auto& row = rows[i];
        if (row.anchorSrc == kInvalidVid || row.columnContribs.empty()) {
          continue;
        }
        const auto& contrib = row.columnContribs[0];
        if (contrib.type() != DataTypeId::kInt64) {
          continue;
        }
        int64_t current = 0;
        if (colBase != nullptr) {
          const auto cur = colBase->get_prop(row.anchorSrc);
          if (cur.type() != DataTypeId::kEmpty) {
            current = cur.as_int64();
          }
        }
        values.emplace_back(
            row.anchorSrc,
            Property::from_int64(numeric::wrapAdd(
                current, numeric::wrapMul(sign, contrib.as_int64()))));
      }
    };
    std::vector<std::thread> workers;
    workers.reserve(threadCount - 1);
    for (size_t w = 1; w < threadCount; ++w) {
      workers.emplace_back(runSlice, w);
    }
    runSlice(0);
    for (auto& worker : workers) {
      worker.join();
    }

    std::vector<std::pair<vid_t, Property>> updates;
    uint64_t writebackWrites = 0;
    for (auto& values : local) {
      writebackWrites += values.size();
      updates.insert(updates.end(), std::make_move_iterator(values.begin()),
                     std::make_move_iterator(values.end()));
    }
    if (!updates.empty()) {
      if (txn) {
        if (!txn->UpdateVertexPropertyBatch(anchor_label_, col.targetPropId,
                                            updates,
                                            max_maintenance_workers_)) {
          THROW_RUNTIME_ERROR(common::stringFormat(
              "Batch vertex property update failed for FILL target {} column "
              "{}",
              target_name_, col.targetPropId));
        }
      } else {
        for (auto& [vid, value] : updates) {
          if (colBase != nullptr) {
            MeasureFillPhysicalWrite([&] {
              colBase->set_any(vid, value);
            });
          } else {
            graph.UpdateVertexProperty(anchor_label_, vid, col.targetPropId,
                                       value, ts);
          }
        }
      }
    }
    if (profile) {
      const auto writeback_ns =
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - writeback_start)
              .count();
      g_fill_maintenance_profile.writeback_ns.fetch_add(
          writeback_ns, std::memory_order_relaxed);
      g_fill_maintenance_profile.writeback_writes.fetch_add(
          writebackWrites, std::memory_order_relaxed);
      LOG(INFO) << "FillMaintenanceProfile[" << target_name_
                << "] batch: match_ns="
                << g_fill_maintenance_profile.match_ns.load(
                       std::memory_order_relaxed)
                << " writeback_ns="
                << g_fill_maintenance_profile.writeback_ns.load(
                       std::memory_order_relaxed)
                << " merge_ns="
                << g_fill_maintenance_profile.merge_ns.load(
                       std::memory_order_relaxed)
                << " count_ns="
                << g_fill_maintenance_profile.count_ns.load(
                       std::memory_order_relaxed)
                << " batches="
                << g_fill_maintenance_profile.batches.load(
                       std::memory_order_relaxed)
                << " pipeline_rows="
                << g_fill_maintenance_profile.pipeline_rows.load(
                       std::memory_order_relaxed)
                << " writeback_writes="
                << g_fill_maintenance_profile.writeback_writes.load(
                       std::memory_order_relaxed);
    }
    return;
  }

  // Workers read the old value, apply the sign and stage per-column
  // (vid, new value) pairs. The column read is const; every thread works on
  // a disjoint row range.
  std::vector<std::unordered_map<int, std::vector<std::pair<vid_t, Property>>>>
      local(threadCount);
  auto runSlice = [&](size_t w) {
    const size_t begin = rows.size() * w / threadCount;
    const size_t end = rows.size() * (w + 1) / threadCount;
    for (size_t i = begin; i < end; ++i) {
      const auto& row = rows[i];
      if (row.anchorSrc == kInvalidVid) {
        continue;
      }
      for (size_t ci = 0; ci < aggregate_columns_.size(); ++ci) {
        const auto& col = aggregate_columns_[ci];
        if (col.targetPropId < 0) {
          continue;
        }
        const auto& contrib = row.columnContribs[ci];
        if (contrib.type() == DataTypeId::kEmpty && !startsNewGroup[i]) {
          continue;
        }
        Property curVal;
        if (!startsNewGroup[i] && targetColumns[ci]) {
          curVal = targetColumns[ci]->get_prop(row.anchorSrc);
        }
        auto newValue = TypedAdd(curVal,
                                 contrib.type() == DataTypeId::kEmpty
                                     ? get_default_value(col.targetType)
                                     : contrib,
                                 sign, col.targetType,
                                 col.wrapsSignedArithmetic);
        ValidateStoredAggregateCount(target_name_, col, curVal, contrib, sign,
                                     newValue, row.anchorSrc);
        local[w][col.targetPropId].emplace_back(row.anchorSrc,
                                               std::move(newValue));
      }
      if (!presence_prop_ids_.empty()) {
        const auto countIndex = *row_count_column_index_;
        const auto& count = aggregate_columns_[countIndex];
        Property current;
        if (!startsNewGroup[i] && targetColumns[countIndex])
          current = targetColumns[countIndex]->get_prop(row.anchorSrc);
        const auto& contribution = row.columnContribs[countIndex];
        auto next = TypedAdd(current,
                            contribution.type() == DataTypeId::kEmpty
                                ? Property::from_int64(0) : contribution,
                            sign, count.targetType, false);
        ValidateStoredAggregateCount(target_name_, count, current, contribution,
                                     sign, next, row.anchorSrc);
        const bool present = !IsNumericZero(next);
        for (size_t pi = 0; pi < presence_prop_ids_.size(); ++pi)
          local[w][presence_prop_ids_[pi]].emplace_back(
              row.anchorSrc, present ? Property::from_bool(true) : presence_defaults_[pi]);
      }
    }
  };
  std::exception_ptr workerError;
  std::mutex workerErrorMutex;
  auto checkedSlice = [&](size_t worker) {
    try {
      runSlice(worker);
    } catch (...) {
      std::lock_guard<std::mutex> lock(workerErrorMutex);
      if (!workerError)
        workerError = std::current_exception();
    }
  };
  std::vector<std::thread> workers;
  workers.reserve(threadCount - 1);
  for (size_t w = 1; w < threadCount; ++w) {
    workers.emplace_back(checkedSlice, w);
  }
  checkedSlice(0);
  for (auto& worker : workers) {
    worker.join();
  }
  if (workerError)
    std::rethrow_exception(workerError);

  // Concatenate the per-column vectors and flush one parallel batch write
  // per target column.
  std::unordered_map<int, std::vector<std::pair<vid_t, Property>>> updates;
  for (auto& workerMap : local) {
    for (auto& [propId, values] : workerMap) {
      auto& target = updates[propId];
      target.insert(target.end(), std::make_move_iterator(values.begin()),
                    std::make_move_iterator(values.end()));
    }
  }
  uint64_t writebackWrites = 0;
  for (auto& [propId, values] : updates) {
    writebackWrites += values.size();
    if (txn) {
      if (!txn->UpdateVertexPropertyBatch(anchor_label_, propId, values,
                                          max_maintenance_workers_)) {
        THROW_RUNTIME_ERROR(common::stringFormat(
            "Batch vertex property update failed for FILL target {} column {}",
            target_name_, propId));
      }
    } else {
      auto colBase = graph.GetVertexPropertyColumn(anchor_label_, propId);
      for (auto& [vid, value] : values) {
        if (colBase) {
          MeasureFillPhysicalWrite([&] {
            colBase->set_any(vid, value);
          });
        } else {
          graph.UpdateVertexProperty(anchor_label_, vid, propId, value, ts);
        }
      }
    }
  }
  if (profile) {
    const auto writeback_ns =
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - writeback_start)
            .count();
    g_fill_maintenance_profile.writeback_ns.fetch_add(
        writeback_ns, std::memory_order_relaxed);
    g_fill_maintenance_profile.writeback_writes.fetch_add(
        writebackWrites, std::memory_order_relaxed);
    LOG(INFO) << "FillMaintenanceProfile[" << target_name_
              << "] batch: match_ns="
              << g_fill_maintenance_profile.match_ns.load(
                     std::memory_order_relaxed)
              << " writeback_ns="
              << g_fill_maintenance_profile.writeback_ns.load(
                     std::memory_order_relaxed)
              << " merge_ns="
              << g_fill_maintenance_profile.merge_ns.load(
                     std::memory_order_relaxed)
              << " count_ns="
              << g_fill_maintenance_profile.count_ns.load(
                     std::memory_order_relaxed)
              << " batches="
              << g_fill_maintenance_profile.batches.load(
                     std::memory_order_relaxed)
              << " pipeline_rows="
              << g_fill_maintenance_profile.pipeline_rows.load(
                     std::memory_order_relaxed)
              << " writeback_writes="
              << g_fill_maintenance_profile.writeback_writes.load(
                     std::memory_order_relaxed);
  }
}

}  // namespace neug
