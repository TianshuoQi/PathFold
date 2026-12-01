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

#include <algorithm>
#include <cctype>
#include <fstream>
#include <iostream>
#include <iterator>
#include <map>
#include <regex>
#include <set>
#include <stdexcept>

namespace {
void require(bool ok, const std::string& message) {
  if (!ok)
    throw std::runtime_error(message);
}

std::string canonical(std::string value) {
  value.erase(std::remove_if(value.begin(), value.end(),
                             [](unsigned char c) { return std::isspace(c); }),
              value.end());
  std::transform(value.begin(), value.end(), value.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  return value;
}

std::string read(const std::filesystem::path& path) {
  std::ifstream input(path);
  require(bool(input), "Cannot read definition: " + path.string());
  return {std::istreambuf_iterator<char>(input),
          std::istreambuf_iterator<char>()};
}
}  // namespace

int main() {
  try {
    const auto& specs = inc_test::allIndexSpecs();
    std::set<std::string> actual;
    std::map<std::string, size_t> counts;
    size_t definitions = 0;
    const std::regex fill(R"(\bFILL\s+([A-Za-z_][A-Za-z_0-9]*)\s*\(([^)]*)\))",
                          std::regex::icase);
    // Every target that some spec times. A spec outside Exp1 may also FILL
    // one of these as an untimed dependency (bi4c builds ROOT_POST, which bi3
    // times), so shared indexes are measured once.
    std::set<std::string> timed_anywhere;
    for (const auto& spec : specs)
      for (const auto& group : spec.edge_groups)
        for (const auto& target : group.fill_targets)
          timed_anywhere.insert(canonical(target));
    for (const auto& spec : specs) {
      require(actual.insert(spec.name).second, "Duplicate index: " + spec.name);
      // The registry also carries BI indexes outside Exp1 (verify_bi_all);
      // they get the same definition/configuration check.
      const auto* query = inc_test::findExp1Query(spec.name);
      if (query != nullptr) {
        ++counts[query->workload];
        const auto entry = std::filesystem::path(INC_WORKLOAD_ROOT) /
                           query->workload / query->directory / "bench.cpp";
        require(std::filesystem::exists(entry),
                "Missing benchmark entry: " + spec.name);
      } else {
        require(spec.name.starts_with("bi"),
                "Non-BI index is outside Exp1: " + spec.name);
        ++counts["bi(extra)"];
      }
      const auto path = inc_test::indexDefinitionPath(spec);
      // A parameterized index (BI15) is defined by parameter.cypher alone;
      // BI13 has both files.
      std::string source;
      const auto parameter = path.parent_path() / "parameter.cypher";
      require(std::filesystem::exists(path) ||
                  std::filesystem::exists(parameter),
              "Cannot read definition: " + path.string());
      if (std::filesystem::exists(path)) {
        source = read(path);
        ++definitions;
      }
      if (std::filesystem::exists(parameter)) {
        source += '\n' + read(parameter);
        ++definitions;
      }
      std::set<std::string> targets;
      for (auto it = std::sregex_iterator(source.begin(), source.end(), fill);
           it != std::sregex_iterator(); ++it) {
        targets.insert(canonical((*it)[1].str() + '(' + (*it)[2].str() + ')'));
      }
      require(!targets.empty(), "Definition has no FILL: " + spec.name);
      require(!spec.snapshot_queries.empty(), "Missing snapshot: " + spec.name);
      require(!spec.cleanup_queries.empty(), "Missing cleanup: " + spec.name);
      std::set<std::string> configured;
      for (const auto& group : spec.edge_groups) {
        require(!group.variants.empty() && !group.fill_targets.empty(),
                "Empty mutation group: " + spec.name + '/' + group.name);
        for (const auto& target : group.fill_targets)
          configured.insert(canonical(target));
      }
      if (query == nullptr) {
        for (auto it = targets.begin(); it != targets.end();) {
          if (!configured.count(*it) && timed_anywhere.count(*it))
            it = targets.erase(it);
          else
            ++it;
        }
      }
      if (targets != configured) {
        for (const auto& target : targets)
          if (!configured.count(target))
            std::cerr << spec.name << " missing configured target " << target
                      << '\n';
        for (const auto& target : configured)
          if (!targets.count(target))
            std::cerr << spec.name << " stale configured target " << target
                      << '\n';
        throw std::runtime_error("Definition/configuration mismatch: " +
                                 spec.name);
      }
    }
    for (const auto& query : inc_test::kExp1Queries)
      require(actual.count(query.index_name),
              "Missing query: " + std::string(query.paper_name));
    for (const auto& [workload, count] : counts)
      std::cout << "CATALOG workload=" << workload << " queries=" << count
                << '\n';
    std::cout << "EXP1_CATALOG_RESULT PASS registered=" << actual.size()
              << " exp1=" << std::size(inc_test::kExp1Queries)
              << " definitions=" << definitions << std::endl;
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "EXP1_CATALOG_RESULT FAIL: " << error.what() << std::endl;
    return 1;
  }
}
