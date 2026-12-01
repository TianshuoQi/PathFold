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
#include <cstddef>
#include <vector>
namespace neug {
namespace catalog { class IndexCatalogEntry; }
namespace main { class ClientContext; }
namespace binder {
class Binder;
class NormalizedSingleQuery;
// Substitute graph aggregates inside online edge weights only after proving
// the stored per-edge aggregate has the same anchored path and bag semantics.
size_t rewriteWeightedPatternAggregates(NormalizedSingleQuery&, Binder&,
    main::ClientContext&, const std::vector<catalog::IndexCatalogEntry*>&);
}
}
