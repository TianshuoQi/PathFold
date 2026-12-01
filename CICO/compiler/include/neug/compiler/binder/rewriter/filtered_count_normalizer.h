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

#include <memory>

namespace neug::main { class ClientContext; }
namespace neug::binder {
class Binder;
class BoundStatement;
struct FilteredCountNormalizations;

// SUM(CASE WHEN x IS NOT NULL AND <region filter> THEN 1 ELSE 0 END) over a
// final OPTIONAL MATCH region equals COUNT(x) after moving the filter into the
// OPTIONAL WHERE, when every aggregate of that part uses the same filter and
// nothing else reads the region (LDBC BI13). The normalization exists only to
// expose a filtered FILL COUNT to the index rewriter: whatever no rewrite
// consumed is restored, so the original plan is unchanged without an index.
std::shared_ptr<FilteredCountNormalizations> normalizeFilteredCounts(
    BoundStatement& statement, main::ClientContext& context, Binder* binder);
void restoreUnusedFilteredCounts(const std::shared_ptr<FilteredCountNormalizations>& state);
}  // namespace neug::binder
