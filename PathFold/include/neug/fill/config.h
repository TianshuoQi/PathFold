/**
 * Copyright 2020 Alibaba Group Holding Limited.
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

#include <array>
#include <cstddef>
#include <cstdlib>
#include <string_view>

// The environment switches read by FILL code (rewrite, build, maintenance),
// in one table. Every switch is read from the environment at the call site,
// each time it is consulted, exactly as the former std::getenv calls did:
// tests and benchmarks change some of them between queries in one process.
// How a value is interpreted (set at all, "1", "0", a list) stays with the
// caller.
//
// Columns: enumerator, variable, component, meaning.
#define NEUG_FILL_FLAGS(X)                                                     \
  /* rewrite */                                                                \
  X(RequireLinearFill, "NEUG_REQUIRE_LINEAR_FILL", "bind",                     \
    "1: reject derived relationships without a schema-proven linear pivot")    \
  X(DisableIndexRewrite, "NEUG_DISABLE_INDEX_REWRITE", "rewrite",              \
    "\"1\": skip FILL index rewriting of queries")                             \
  X(IndexRewriteAllowTargets, "NEUG_INDEX_REWRITE_ALLOW_TARGETS", "rewrite",   \
    "comma-separated FILL targets a rewrite may use")                          \
  X(IndexRewriteSearchMode, "NEUG_INDEX_REWRITE_SEARCH_MODE", "rewrite",       \
    "rewrite choice: greedy (unset) or selection's heuristic|search")          \
  X(IndexRewriteSearchTrace, "NEUG_INDEX_REWRITE_SEARCH_TRACE", "rewrite",     \
    "log the cost search over rewrite choices")                                \
  X(IndexRewritePrepareProfile, "NEUG_INDEX_REWRITE_PREPARE_PROFILE",          \
    "rewrite", "\"1\": time the phases of a prepared rewrite choice")          \
  X(ProfileIndexRewrite, "NEUG_PROFILE_INDEX_REWRITE", "rewrite",              \
    "\"1\": log the elapsed rewrite time per statement")                       \
  X(ProfileIndexRewriteStages, "NEUG_PROFILE_INDEX_REWRITE_STAGES", "rewrite", \
    "\"1\": log per-stage rewrite times; read once per process")               \
  X(IndexRewriteProfileLabel, "NEUG_INDEX_REWRITE_PROFILE_LABEL", "rewrite",   \
    "label printed with NEUG_PROFILE_INDEX_REWRITE and the stage times")       \
  X(VariadicAnchorPlan, "NEUG_VARIADIC_ANCHOR_PLAN", "rewrite",                \
    "diagnostic override for variadic anchors: split|connected")               \
  /* build */                                                                  \
  X(AllowLegacyFillExpressions, "NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "build", \
    "\"1\": accept legacy FILL value expressions")                             \
  X(BenchmarkFastFreshRelFill, "NEUG_BENCHMARK_FAST_FRESH_REL_FILL", "build",  \
    "\"1\": bulk-write a fresh, unmaintained derived REL FILL")                \
  /* maintenance */                                                            \
  X(BenchmarkSkipFillMaintainers, "NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS",      \
    "maintain", "\"1\": register no maintainers (static-data benchmarks)")     \
  X(FillMaintenanceProfile, "NEUG_FILL_MAINTENANCE_PROFILE", "maintain",       \
    "log maintenance timings and paths")                                       \
  X(IncWritebackProfile, "NEUG_INC_WRITEBACK_PROFILE", "maintain",             \
    "\"1\": profile FILL write-back")                                          \
  X(DisableAnchoredFillMaintenance, "NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE",  \
    "maintain", "use the legacy maintainers instead of the anchored plan")     \
  X(DisableFillPushdown, "NEUG_DISABLE_FILL_PUSHDOWN", "maintain",             \
    "anchored plan without the contribution Project + GroupBy tail")           \
  X(DisableCarrierBatchParallel, "NEUG_DISABLE_CARRIER_BATCH_PARALLEL",        \
    "maintain", "serial carrier batches")                                      \
  X(DisableCarrierPathCount, "NEUG_DISABLE_CARRIER_PATH_COUNT", "maintain",    \
    "no carrier path count specialization")                                    \
  X(DisableCarrierPathDelta, "NEUG_DISABLE_CARRIER_PATH_DELTA", "maintain",    \
    "no carrier path delta specialization")                                    \
  X(DisableDirectCountCache, "NEUG_DISABLE_DIRECT_COUNT_CACHE", "maintain",    \
    "no directed neighbour count cache")                                       \
  X(DisableDirectedTwoHopCount, "NEUG_DISABLE_DIRECTED_TWO_HOP_COUNT",         \
    "maintain", "no directed two-hop count specialization")                    \
  X(DisableEndpointPairJoin, "NEUG_DISABLE_ENDPOINT_PAIR_JOIN", "maintain",    \
    "no endpoint pair join specialization")                                    \
  X(DisableFactorizedTwoHopCount, "NEUG_DISABLE_FACTORIZED_TWO_HOP_COUNT",     \
    "maintain", "no factorized two-hop count specialization")                  \
  X(DisableFilteredNodeCount, "NEUG_DISABLE_FILTERED_NODE_COUNT", "maintain",  \
    "no filtered node count specialization")                                   \
  X(DisableFilteredTwoHopCount, "NEUG_DISABLE_FILTERED_TWO_HOP_COUNT",         \
    "maintain", "no filtered two-hop count specialization")                    \
  X(DisableParallelKeyedSource, "NEUG_DISABLE_PARALLEL_KEYED_SOURCE",          \
    "maintain", "serial keyed source refresh")                                 \
  X(DisableRecursiveDistinctCount, "NEUG_DISABLE_RECURSIVE_DISTINCT_COUNT",    \
    "maintain", "no recursive DISTINCT count specialization")                  \
  X(DisableSparseDateWindow, "NEUG_DISABLE_SPARSE_DATE_WINDOW", "maintain",    \
    "no sparse date-window count specialization")                              \
  X(DisableStudyPairCountMin, "NEUG_DISABLE_STUDY_PAIR_COUNT_MIN", "maintain", \
    "no study-pair MIN specialization (BI20)")                                 \
  X(DisableUniqueWalkMaintenance, "NEUG_DISABLE_UNIQUE_WALK_MAINTENANCE",      \
    "maintain", "no unique walk specialization")                               \
  X(FillMaintenanceMaxThreads, "NEUG_FILL_MAINTENANCE_MAX_THREADS",            \
    "maintain", "N > 0: cap the sorted-run and ROOT_POST climb pools at N")

// Fault injection used by the maintenance audits (tests/inc regression).
// Separate from the switches above; available in every build because the
// audits run on Release builds.
#define NEUG_FILL_TEST_HOOKS(X)                                           \
  X(FailSourceRefresh, "NEUG_TEST_FAIL_SOURCE_REFRESH",                   \
    "fail keyed source refresh")                                          \
  X(FailSourceRefreshTarget, "NEUG_TEST_FAIL_SOURCE_REFRESH_TARGET",      \
    "restrict FailSourceRefresh to one FILL target")                      \
  X(FailAggregateOccurrence, "NEUG_TEST_FAIL_AGGREGATE_OCCURRENCE",       \
    "fail an aggregate occurrence update")                                \
  X(FailIndexRewrite, "NEUG_TEST_FAIL_INDEX_REWRITE",                     \
    "fail RewriterV4 after it modified the query")                        \
  X(CheckRewriteDecline, "NEUG_TEST_CHECK_REWRITE_DECLINE",               \
    "longest order: fail if a declining route changed the statement")     \
  X(FailCarrierDeltaAfterEnum, "NEUG_TEST_FAIL_CARRIER_DELTA_AFTER_ENUM", \
    "fail a carrier delta after enumeration")

namespace neug {
namespace fill {

struct EnvSwitch {
  std::string_view variable;
  std::string_view component;
  std::string_view meaning;
};

#define NEUG_FILL_ENUMERATOR(name, variable, ...) name,
enum class Flag : std::size_t { NEUG_FILL_FLAGS(NEUG_FILL_ENUMERATOR) };
enum class TestHook : std::size_t {
  NEUG_FILL_TEST_HOOKS(NEUG_FILL_ENUMERATOR)
};
#undef NEUG_FILL_ENUMERATOR

#define NEUG_FILL_FLAG_ENTRY(name, variable, component, meaning) \
  EnvSwitch{variable, component, meaning},
#define NEUG_FILL_HOOK_ENTRY(name, variable, meaning) \
  EnvSwitch{variable, "test", meaning},
inline constexpr std::array kFlags{NEUG_FILL_FLAGS(NEUG_FILL_FLAG_ENTRY)};
inline constexpr std::array kTestHooks{
    NEUG_FILL_TEST_HOOKS(NEUG_FILL_HOOK_ENTRY)};
#undef NEUG_FILL_FLAG_ENTRY
#undef NEUG_FILL_HOOK_ENTRY

// The variable's current value, or nullptr: std::getenv at the call.
inline const char* env(Flag flag) {
  return std::getenv(kFlags[static_cast<std::size_t>(flag)].variable.data());
}
inline const char* env(TestHook hook) {
  return std::getenv(
      kTestHooks[static_cast<std::size_t>(hook)].variable.data());
}

}  // namespace fill
}  // namespace neug
