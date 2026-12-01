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

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <sstream>
#include <string>
#include <string_view>
#include <vector>

#include <glog/logging.h>

#include "neug/fill/config.h"

namespace neug::binder {

// Per-stage index rewrite timers, enabled by
// NEUG_PROFILE_INDEX_REWRITE_STAGES=1 (perf and valgrind are unavailable on
// the benchmark host). Each outermost BoundStatementRewriter::rewrite logs one
// line, NEUG_INDEX_REWRITE_STAGES, with a per-thread sequence number and, for
// every stage entered, its call count and inclusive time. Stages nest (the
// V4 visit includes its MATCH clauses, which include findMatch), and rewrites
// invoked recursively from source-query binding are counted in the outer line
// as stage "rewrite.nested". When the flag is unset a timer costs one branch
// on a cached static.
inline bool rewriteStageProfileEnabled() {
  static const bool enabled = [] {
    const char* value =
        neug::fill::env(neug::fill::Flag::ProfileIndexRewriteStages);
    return value != nullptr && std::string_view(value) == "1";
  }();
  return enabled;
}

struct RewriteStageTotal {
  const char* name;
  uint64_t calls;
  uint64_t nanos;
};

inline thread_local std::vector<RewriteStageTotal> rewriteStageTotals;
inline thread_local uint64_t rewriteStageSequence = 0;

inline void addRewriteStageTime(const char* name, uint64_t nanos) {
  for (auto& total : rewriteStageTotals) {
    if (total.name == name || std::strcmp(total.name, name) == 0) {
      ++total.calls;
      total.nanos += nanos;
      return;
    }
  }
  rewriteStageTotals.push_back({name, 1, nanos});
}

// Times one stage; `name` must be a string literal.
class RewriteStageTimer {
 public:
  explicit RewriteStageTimer(const char* name)
      : name_(rewriteStageProfileEnabled() ? name : nullptr) {
    if (name_ != nullptr) started_ = std::chrono::steady_clock::now();
  }
  ~RewriteStageTimer() { stop(); }
  RewriteStageTimer(const RewriteStageTimer&) = delete;
  RewriteStageTimer& operator=(const RewriteStageTimer&) = delete;

  // Records the stage now instead of at scope exit.
  void stop() {
    if (name_ == nullptr) return;
    addRewriteStageTime(
        name_, static_cast<uint64_t>(
                   std::chrono::duration_cast<std::chrono::nanoseconds>(
                       std::chrono::steady_clock::now() - started_)
                       .count()));
    name_ = nullptr;
  }

 private:
  const char* name_;
  std::chrono::steady_clock::time_point started_;
};

// Times one call: `timeRewriteStage("stage", [&] { return pass(...); })`.
template <typename Fn>
decltype(auto) timeRewriteStage(const char* name, Fn&& fn) {
  RewriteStageTimer timer(name);
  return fn();
}

// Opened by the outermost rewrite: clears the totals, and on exit logs them
// in first-entered order.
class RewriteStageProfileScope {
 public:
  explicit RewriteStageProfileScope(bool outermost)
      : active_(outermost && rewriteStageProfileEnabled()) {
    if (active_) rewriteStageTotals.clear();
  }
  ~RewriteStageProfileScope() {
    if (!active_) return;
    const char* label =
        neug::fill::env(neug::fill::Flag::IndexRewriteProfileLabel);
    std::ostringstream line;
    line << "NEUG_INDEX_REWRITE_STAGES label="
         << (label == nullptr ? "unlabeled" : label)
         << " seq=" << ++rewriteStageSequence;
    for (const auto& total : rewriteStageTotals) {
      line << ' ' << total.name << '=' << total.calls << 'x'
           << static_cast<double>(total.nanos) / 1000.0 << "us";
    }
    LOG(INFO) << line.str();
    rewriteStageTotals.clear();
  }
  RewriteStageProfileScope(const RewriteStageProfileScope&) = delete;
  RewriteStageProfileScope& operator=(const RewriteStageProfileScope&) = delete;

 private:
  bool active_;
};

}  // namespace neug::binder
