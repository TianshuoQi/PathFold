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
#include "framework/exp1_catalog.h"
#include "framework/index_spec.h"
#include "framework/workload_specs.h"

#include <algorithm>
#include <cstdlib>
#include <iterator>
#include <numeric>
#include <set>
#include <sstream>
#include <stdexcept>

namespace inc_test {

const std::vector<IndexSpec>& allIndexSpecs() {
  static const auto specs = [] {
    std::vector<IndexSpec> combined;
    // Preserve the original registry and mutation order for reproducible seeds.
    for (auto workload : {biIndexSpecs(), icIndexSpecs(), lsqbIndexSpecs(),
                          finbenchIndexSpecs(), hetionetIndexSpecs()}) {
      combined.insert(combined.end(), std::make_move_iterator(workload.begin()),
                      std::make_move_iterator(workload.end()));
    }
    return combined;
  }();
  return specs;
}

const IndexSpec* findIndexSpec(const std::string& name) {
  const auto& specs = allIndexSpecs();
  const auto it =
      std::find_if(specs.begin(), specs.end(),
                   [&](const auto& spec) { return spec.name == name; });
  return it == specs.end() ? nullptr : &*it;
}

std::filesystem::path indexDefinitionPath(const IndexSpec& spec) {
  if (const char* root = std::getenv("NEUG_BI_INDEX_ROOT")) {
    if (*root != '\0' && spec.name.starts_with("bi")) {
      const auto directory = spec.name == "bi14a" ? "bi14" : spec.name;
      return std::filesystem::path(root) / directory / "index.cypher";
    }
  }
  const auto* query = findExp1Query(spec.name);
  if (query == nullptr) {
    if (spec.name.starts_with("bi"))
      return std::filesystem::path(INC_INDEX_ROOT) / "bi" / spec.name / "index.cypher";
    throw std::runtime_error("Index is outside the Exp1 catalog: " + spec.name);
  }
  return std::filesystem::path(INC_INDEX_ROOT) / query->workload /
         query->directory / "index.cypher";
}

std::vector<size_t> selectedEdgeGroups(const IndexSpec& spec) {
  std::vector<size_t> indices;
  const char* filter = std::getenv("NEUG_INC_MUTATIONS");
  if (filter == nullptr || *filter == '\0') {
    indices.resize(spec.edge_groups.size());
    std::iota(indices.begin(), indices.end(), 0);
    return indices;
  }
  std::set<std::string> requested;
  std::istringstream names(filter);
  std::string name;
  while (std::getline(names, name, ','))
    requested.insert(name);
  for (size_t i = 0; i < spec.edge_groups.size(); ++i) {
    if (requested.erase(spec.edge_groups[i].name))
      indices.push_back(i);
  }
  if (!requested.empty())
    throw std::runtime_error("Unknown mutation group for " + spec.name + ": " +
                             *requested.begin());
  return indices;
}

}  // namespace inc_test
