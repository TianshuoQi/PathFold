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

#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/allocators.h"

namespace bi_test {

struct EdgeVariant {
  std::string source_label;
  std::string edge_label;
  std::string destination_label;
  // Names of all edge properties that must be preserved across the direct
  // delete/reinsert cycle, in the order returned by the sampling query.
  std::vector<std::string> properties;
  std::map<std::string, std::string> property_defaults;
};

struct EdgeGroup {
  std::string name;
  std::vector<EdgeVariant> variants;
  // Materialized FILL targets maintained by this mutation group. Benchmark
  // maintenance time is compared only with the hot internal FILL execution
  // time of these targets.
  std::vector<std::string> fill_targets;
};

struct IndexSpec {
  std::string name;
  std::vector<std::string> snapshot_queries;
  std::vector<EdgeGroup> edge_groups;
  std::vector<std::string> cleanup_queries = {};
};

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

const std::vector<IndexSpec>& allIndexSpecs();
const IndexSpec* findIndexSpec(const std::string& name);
std::filesystem::path indexTestDirectory(const std::string& name);

// Reference BI scripts default to the checked-in bi/ snapshot. Set
// BI_INDEX_ROOT to read another ldbc-bi directory without rebuilding.
std::filesystem::path indexScriptPath(const IndexSpec& spec);
std::string bi13EndDate();
bool readIndexStatements(const IndexSpec& spec,
                         std::vector<std::string>& statements);
bool validateIndexDefinition(const IndexSpec& spec);

bool execute(neug::Connection& connection, const std::string& query,
             const char* mode = "update",
             double* internal_execution_seconds = nullptr);
bool setupIndex(neug::Connection& connection, const IndexSpec& spec);
bool setupIndexForBenchmark(
    neug::Connection& connection, const IndexSpec& spec,
    const std::vector<std::string>& fill_targets,
    std::vector<double>& fill_execution_seconds_by_target);
bool cleanupIndex(neug::NeugDB& db, neug::Connection& connection,
                  const IndexSpec* spec = nullptr);

std::vector<std::string> snapshot(neug::Connection& connection,
                                  const IndexSpec& spec, bool& ok);
bool compareSnapshots(const std::vector<std::string>& incremental,
                      const std::vector<std::string>& rebuilt,
                      const std::string& label);

EdgeSample sampleEdges(neug::Connection& connection, const EdgeGroup& group,
                       double percentage, uint32_t seed, bool& ok);
int64_t sampleSize(const EdgeSample& sample);
bool deleteEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample);
bool insertEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample);

}  // namespace bi_test
