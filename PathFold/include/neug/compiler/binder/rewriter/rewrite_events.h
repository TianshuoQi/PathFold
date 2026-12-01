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
#include <stdexcept>
#include <string>

namespace neug::binder {
// Index rewrites committed by this thread's compilations (every "Successfully
// applied" site). The plan cache records the delta of one compile, so a caller
// can tell whether an alternative text of the same query reads more indexes.
inline thread_local uint64_t committedIndexRewrites = 0;

// A failure inside the FILL index rewrite stage (audit A4). The binder
// rethrows every exception of that stage as this type, so the caller can bind
// the statement again without index rewriting instead of failing the query.
class IndexRewriteFailure : public std::runtime_error {
 public:
  using std::runtime_error::runtime_error;
};

// Rewrite failures this thread contained. A compile that contained one is
// never cached: a later run of the same text retries the rewrite.
inline thread_local uint64_t containedIndexRewriteFailures = 0;

// Counts a contained failure and logs it: one VLOG(1) line per occurrence
// with the counters, and a WARNING on the 1st, 2nd, 4th, 8th, ... occurrence
// of the same reason, so a deterministic failure does not flood the log.
void noteContainedIndexRewriteFailure(const std::string& reason,
                                      const char* where,
                                      uint64_t committedAtStart,
                                      uint64_t committedDiscarded);
}  // namespace neug::binder
