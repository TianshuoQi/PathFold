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
}  // namespace neug
