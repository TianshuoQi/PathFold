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

#include <utility>
#include "framework/index_spec.h"

namespace inc_test::spec_builders {

inline EdgeVariant edge(
    std::string source, std::string label, std::string destination,
    std::vector<std::string> properties = {},
    std::map<std::string, std::string> property_defaults = {}) {
  return {std::move(source), std::move(label), std::move(destination),
          std::move(properties), std::move(property_defaults)};
}

inline EdgeGroup group(std::string name, std::vector<EdgeVariant> variants) {
  return {std::move(name), std::move(variants), {}};
}

inline EdgeGroup withFillTargets(EdgeGroup edge_group,
                                 std::vector<std::string> fill_targets) {
  edge_group.fill_targets = std::move(fill_targets);
  return edge_group;
}

inline std::vector<std::string> dropProperties(
    const std::vector<std::pair<std::string, std::string>>& columns) {
  std::vector<std::string> cleanup;
  cleanup.reserve(columns.size());
  for (const auto& [table, column] : columns)
    cleanup.push_back("ALTER TABLE " + table + " DROP IF EXISTS " + column);
  return cleanup;
}

inline std::vector<std::string> dropTables(std::vector<std::string> tables) {
  std::vector<std::string> cleanup;
  cleanup.reserve(tables.size());
  for (const auto& table : tables)
    cleanup.push_back("DROP TABLE IF EXISTS " + table);
  return cleanup;
}

}  // namespace inc_test::spec_builders
