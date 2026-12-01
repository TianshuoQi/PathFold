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

#include <string_view>

namespace neug::catalog { class FillIndexAuxInfo; }
namespace neug::common { struct PatternIR; }
namespace neug::main { class ClientContext; }

namespace neug::binder {
class BoundMatchClause;
bool provesProjectionRowSource(const catalog::FillIndexAuxInfo&, main::ClientContext&);
bool projectionRowPredicatesCovered(const catalog::FillIndexAuxInfo&, const common::PatternIR&,
                                   const common::PatternIR&, const BoundMatchClause&);

// Persisted in FillIndexAuxInfo::predicateTemplates. This is a row-multiplicity
// contract, not a source predicate: a fixed-hop derived relationship stores
// exactly the set of its two endpoint identities. Local substitution requires
// a duplicate-insensitive consumer and a closed boundary of retained keys.
inline constexpr std::string_view ENDPOINT_SET_CONTRACT =
    "@fill-rel-endpoint-set-v1";

// The source includes at least one recursive relationship. PatternIR does not
// store path bounds or semantics, so every use must rebind sourceQuery and
// prove all matched path contracts, then use a duplicate-insensitive consumer.
// Recursive physical labels retain their whole traversal domain, including
// endpoint partitions reachable only by a zero-hop path.
inline constexpr std::string_view RECURSIVE_ENDPOINT_CONTRACT =
    "@fill-rel-recursive-endpoints-v1";

}  // namespace neug::binder
