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

namespace neug {
namespace catalog { class FillIndexAuxInfo; }
namespace main { class ClientContext; }
namespace binder {

// Prove that a derived aggregate relation has exactly one row for each
// nonempty pair of endpoint identities. Its stored aggregate values are not
// part of this contract and must not be substituted in a presence-only read.
// The caller must separately prove that the query consumes only the endpoint
// set and that every physical member of a label family satisfies this proof.
bool provesAggregateEndpointSetSource(
    const catalog::FillIndexAuxInfo& info, main::ClientContext& context);

}
}
