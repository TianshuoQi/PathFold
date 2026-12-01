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
#include <cstdlib>
#include <string_view>
namespace neug {
// Resource budgets for source graph statistics. A zero is an explicit bound,
// not a request for an unlimited scan. Missing observations remain unknown.
struct DegreeStatisticsLimits {
  uint64_t vertex_slots = 20'000'000;
  uint64_t edge_visits = 25'000'000;
  uint64_t pair_vertex_visits = 40'000'000;
  // Exact property frequencies are opt-in: ordinary metadata refreshes must
  // not acquire an additional full-property scan implicitly.
  uint64_t property_vertex_visits = 0;
  uint64_t property_max_distinct_values = 65'536;
};

// Degree, endpoint-pair and property synopses are read only by selection's
// cardinality estimates (NEUG_CARDINALITY_ESTIMATOR=selection, which every
// selection pricing environment sets) and by the cost-based rewrite search
// (NEUG_INDEX_REWRITE_SEARCH_MODE=search). develop's default planning uses
// the vertex and edge counts alone, so without either switch the synopsis
// budgets are zero: no adjacency scan at open or refresh, and every degree
// observation is reported as unknown. The counts are always collected.
inline bool DegreeStatisticsRequested() {
  const char* estimator = std::getenv("NEUG_CARDINALITY_ESTIMATOR");
  const char* search = std::getenv("NEUG_INDEX_REWRITE_SEARCH_MODE");
  return (estimator != nullptr && std::string_view(estimator) == "selection") ||
         (search != nullptr && std::string_view(search) == "search");
}

inline DegreeStatisticsLimits EffectiveDegreeStatisticsLimits(
    const DegreeStatisticsLimits& configured) {
  if (DegreeStatisticsRequested()) return configured;
  DegreeStatisticsLimits countsOnly = configured;
  countsOnly.vertex_slots = 0;
  countsOnly.edge_visits = 0;
  countsOnly.pair_vertex_visits = 0;
  countsOnly.property_vertex_visits = 0;
  return countsOnly;
}
}  // namespace neug
