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

#include <cstddef>
#include <filesystem>
#include <map>
#include <string>
#include <vector>

namespace inc_test {

struct EdgeVariant {
  std::string source_label;
  std::string edge_label;
  std::string destination_label;
  // Names of all edge properties that must be preserved across the direct
  // delete/reinsert cycle, in the order returned by the sampling query.
  std::vector<std::string> properties;
  std::map<std::string, std::string> property_defaults;
  // Select physical multiset members using all sampled properties. Required
  // when parallel edges between the same endpoints carry different payloads.
  bool delete_by_properties = false;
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

const std::vector<IndexSpec>& allIndexSpecs();
const IndexSpec* findIndexSpec(const std::string& name);
std::filesystem::path indexDefinitionPath(const IndexSpec& spec);
std::vector<size_t> selectedEdgeGroups(const IndexSpec& spec);

}  // namespace inc_test
