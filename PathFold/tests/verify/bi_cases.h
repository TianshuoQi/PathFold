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

#include <map>
#include <string>
#include <vector>

#include "framework/test_common.h"

namespace bi_verify {

enum class Expectation { kSuccess, kReject };

struct SetupStep {
  std::string label;
  std::string query;
  Expectation expectation = Expectation::kSuccess;
  // A rejection must contain at least one of these case-insensitive fragments.
  std::vector<std::string> error_fragments;
  // Direct graph reads that must remain identical across a rejected FILL.
  std::vector<std::string> unchanged_queries;
};

struct EquivalenceCheck {
  std::string label;
  std::string materialized_query;
  // Runs on an independently updated database with no FILL definitions.
  std::string source_query;
  // For NODE COUNT only, independently enumerate every carrier ID and pad
  // source groups absent from source_query with INT64 zero in the driver.
  // This preserves full zero-state coverage without an expensive OPTIONAL
  // expansion of the entire source pattern. Derived/SUM checks leave empty.
  std::string zero_carriers_query;
};

struct RewriteCheck {
  std::string label;
  std::string query;
  bool expect_rewrite = false;
  // A successful plan must reference at least one materialized field/table.
  // A fallback plan must reference none of them.
  std::vector<std::string> plan_markers;
};

struct BiCase {
  std::string name;
  std::string base_name;
  std::string notes;
  std::vector<SetupStep> setup;
  std::vector<EquivalenceCheck> checks;
  std::vector<RewriteCheck> rewrites;
  std::vector<inc_test::EdgeGroup> edge_groups;
  // Group-name key; query order matches EdgeGroup::variants exactly. Each
  // query returns physical source ID and destination ID, selecting witnesses
  // of this case's source pattern. The driver appends LIMIT and fetches the
  // original edge properties by label and directed endpoint pair.
  // An empty string requests generic raw sampling.
  std::map<std::string, std::vector<std::string>> sample_queries;
};

const std::vector<BiCase>& allCases();

}  // namespace bi_verify
