/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
#pragma once

#include <glog/logging.h>

#include <map>
#include <shared_mutex>
#include <string>
#include <vector>

#include "neug/compiler/common/types/types.h"
#include "neug/compiler/planner/graph_planner.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/common/types/value.h"
#include "neug/execution/execute/query_cache.h"
#include "neug/execution/utils/opr_timer.h"
#include "neug/generated/proto/plan/physical.pb.h"
#include "neug/main/query_result.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/access_mode.h"
#include "neug/utils/allocators.h"
#include "neug/utils/degree_statistics_limits.h"
#include "neug/utils/result.h"

namespace neug {
class FillIndexMaintenanceRegistry;
}  // namespace neug

namespace neug {

struct ParallelFillExecution {
  QueryResult result;
  double elapsed_ms;
  uint64_t rss_start_bytes = 0;
  uint64_t rss_peak_bytes = 0;
};

struct ParallelIndexTask {
  std::string name;
  std::string query;
  std::string access_mode;
  std::vector<size_t> dependencies;
  // A positive value overrides the batch-level threads_per_task setting.
  // Zero preserves the existing batch-level default.
  int32_t num_threads = 0;
  // Higher-priority ready tasks are scheduled first. Equal priorities retain
  // the input order.
  int32_t priority = 0;
  // Optional capacity consumed while this task is active. Zero means the task
  // is not governed by the batch-level resource capacity.
  int32_t resource_units = 0;
  // Estimated peak memory reserved by the scheduler while this task is active.
  // Zero disables memory admission control for this task.
  uint64_t memory_reservation_bytes = 0;
  // Tasks with the same non-empty group never execute concurrently.
  std::string exclusive_group;
};

struct ParallelIndexExecution {
  QueryResult result;
  double elapsed_ms;
  uint64_t rss_start_bytes = 0;
  uint64_t rss_peak_bytes = 0;
};

class QueryProcessor {
 public:
  QueryProcessor(
      PropertyGraph& graph, std::shared_ptr<IGraphPlanner> planner,
      std::shared_ptr<execution::GlobalQueryCache> global_query_cache,
      Allocator& alloc, int32_t max_num_threads, bool is_read_only = false,
      FillIndexMaintenanceRegistry* fillRegistry = nullptr,
      DegreeStatisticsLimits degreeStatisticsLimits = {})
      : g_(graph),
        planner_(planner),
        global_query_cache_(global_query_cache),
        allocator_(alloc),
        max_num_threads_(max_num_threads),
        is_read_only_(is_read_only),
        fill_registry_(fillRegistry),
        degree_statistics_limits_(degreeStatisticsLimits) {}

  QueryProcessor(
      PropertyGraph& graph, std::shared_ptr<IGraphPlanner> planner,
      std::shared_ptr<execution::GlobalQueryCache> global_query_cache,
      Allocator& alloc, int32_t max_num_threads, bool is_read_only,
      bool enable_weighted_shortest_procedure,
      FillIndexMaintenanceRegistry* fillRegistry = nullptr,
      DegreeStatisticsLimits degreeStatisticsLimits = {})
      : g_(graph),
        planner_(planner),
        global_query_cache_(global_query_cache),
        allocator_(alloc),
        max_num_threads_(max_num_threads),
        is_read_only_(is_read_only),
        enable_weighted_shortest_procedure_(
            enable_weighted_shortest_procedure),
        fill_registry_(fillRegistry),
        degree_statistics_limits_(degreeStatisticsLimits) {}

  result<QueryResult> execute(const std::string& query_string,
                              const std::string& access_mode,
                              const execution::ParamsMap& parameters = {},
                              int32_t num_threads = 0);

  result<QueryResult> execute(const std::string& query_string,
                              const std::string& access_mode,
                              const rapidjson::Value& parameters_json,
                              int32_t num_threads = 0);

  // Embedded statements resume at the committed TP snapshot when the service
  // relinquishes the database. Call only after its transactions have drained.
  void SetSnapshotTimestamp(timestamp_t timestamp) {
    std::unique_lock<std::shared_mutex> lock(mutex_);
    snapshot_timestamp_ = timestamp;
  }

  result<std::vector<ParallelFillExecution>> execute_parallel_node_fills(
      const std::vector<std::string>& query_strings, size_t worker_count,
      int32_t threads_per_fill = 1, bool profile_memory = false);

  result<std::vector<ParallelIndexExecution>> execute_parallel_index_tasks(
      const std::vector<ParallelIndexTask>& tasks, size_t worker_count,
      int32_t threads_per_task = 1, bool profile_memory = false,
      int32_t resource_capacity = 0, int32_t thread_capacity = 0,
      uint64_t memory_capacity_bytes = 0,
      uint64_t min_available_memory_bytes = 0);

 private:
  struct ExtendedIndexRef {
    common::table_id_t table_id;
    std::string entry_name;
  };

  result<std::pair<AccessMode, std::shared_ptr<execution::CacheValue>>>
  check_and_retrieve_pipeline(const std::string& query_string,
                              const std::string& access_mode,
                              int32_t& num_threads,
                              std::vector<ExtendedIndexRef>* created_indexes =
                                  nullptr);

  result<QueryResult> execute_internal(
      const std::string& query_string,
      std::shared_ptr<execution::CacheValue> cache_value,
      AccessMode access_mode, const execution::ParamsMap& parameters = {},
      int32_t num_threads = 0,
      const std::vector<ExtendedIndexRef>& created_indexes = {},
      bool finalize_execution = true,
      bool enable_fill_maintenance = true,
      bool* empty_fill_materialization = nullptr,
      const neug::MetaDatas* original_result_schema = nullptr);

  std::vector<ExtendedIndexRef> snapshot_extended_indexes() const;
  std::optional<execution::ParamsMap> typed_fill_parameters(
      const std::string& query_string, const rapidjson::Value& parameters,
      int32_t num_threads);
  void rollback_extended_indexes(
      const std::vector<ExtendedIndexRef>& indexes) const;
  // Flip BUILDING → READY for extended indexes created while binding this
  // statement, after its pipeline has written the full materialization.
  void mark_created_extended_indexes_ready(
      const std::vector<ExtendedIndexRef>& indexes) const;

  bool need_exclusive_lock(AccessMode access_mode);

  void update_compiler_meta_if_needed(const physical::ExecutionFlag& flags,
                                      AccessMode mode,
                                      bool single_statement = false);

  PropertyGraph& g_;
  std::shared_ptr<IGraphPlanner> planner_;
  std::shared_ptr<execution::GlobalQueryCache> global_query_cache_;
  Allocator& allocator_;
  int32_t max_num_threads_;
  bool is_read_only_ = false;
  bool enable_weighted_shortest_procedure_ = false;
  timestamp_t snapshot_timestamp_ = 0;

  FillIndexMaintenanceRegistry* fill_registry_{nullptr};
  const DegreeStatisticsLimits degree_statistics_limits_;

  std::shared_mutex mutex_;
};

}  // namespace neug
