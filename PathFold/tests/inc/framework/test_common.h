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
#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "framework/index_spec.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/allocators.h"

namespace inc_test {

struct EdgeRow {
  std::vector<std::string> values;
};

using EdgeSample = std::vector<std::vector<EdgeRow>>;

// Owns the allocator for all direct storage writes for as long as its DB is
// open. StorageAPUpdateInterface performs the physical CSR mutation and FILL
// maintainer notification without going through Cypher planning/execution.
class DirectMutator {
 public:
  explicit DirectMutator(neug::NeugDB& db);
  // Recreate the storage interface after schema-changing DDL while retaining
  // the allocator that owns memory used by restored edges until DB close.
  void refresh();
  neug::StorageAPUpdateInterface& interface() { return *interface_; }

 private:
  neug::NeugDB& db_;
  neug::Allocator allocator_;
  std::unique_ptr<neug::StorageAPUpdateInterface> interface_;
};

bool execute(neug::Connection& connection, const std::string& query,
             const char* mode = "update",
             double* internal_execution_seconds = nullptr,
             double* internal_writeback_seconds = nullptr);
bool setupIndex(neug::Connection& connection, const IndexSpec& spec);
bool setupIndexForBenchmark(
    neug::Connection& connection, const IndexSpec& spec,
    const std::vector<std::string>& fill_targets,
    std::vector<double>& fill_execution_seconds_by_target,
    std::vector<double>* fill_writeback_seconds_by_target = nullptr);
bool cleanupIndex(neug::NeugDB& db, neug::Connection& connection,
                  const IndexSpec* spec = nullptr);

std::vector<std::string> snapshot(neug::Connection& connection,
                                  const IndexSpec& spec, bool& ok);
bool compareSnapshots(const std::vector<std::string>& incremental,
                      const std::vector<std::string>& rebuilt,
                      const std::string& label);

bool validateMaintenanceSubscriptions(neug::NeugDB& db, const EdgeGroup& group,
                                      bool every_variant = true);
std::string baseEdgeFingerprint(neug::NeugDB& db, const EdgeGroup& group);

EdgeSample sampleEdges(neug::NeugDB& db, neug::Connection& connection,
                       const EdgeGroup& group, double percentage, uint32_t seed,
                       bool& ok, std::vector<size_t>* populations = nullptr);
int64_t sampleSize(const EdgeSample& sample);
bool deleteEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample,
                 const std::vector<size_t>* prefix_counts = nullptr);
bool insertEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample,
                 const std::vector<size_t>* prefix_counts = nullptr);

}  // namespace inc_test
