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

#include <string>

#include "neug/compiler/binder/rewriter/rewrite_order.h"

namespace neug::main {
class ClientContext;
}
namespace neug::binder {
class Binder;
class BoundStatement;
class NormalizedSingleQuery;
// A bounded scalar SET grammar whose writes are independent of every FILL
// source and target in the current catalog. Unknown provenance fails closed.
// This permits pricing complete read/write alternatives; it does not itself
// certify any substitution.
bool isIndependentTerminalPropertySet(const BoundStatement& statement,
                                      main::ClientContext& context);
// Prove an identity-keyed, deterministic COUNT-to-SUM pipeline including its
// exact OPTIONAL and grouping boundaries. This grants no flat-graph contract.
bool supportsStagedCountSumFill(const NormalizedSingleQuery& source,
                               const std::string& anchorUniqueName);
// Match an ordered, typed computation prefix against a registered FILL source.
// Discovery requires only the original query and the ready index catalog.
void rewriteComputationPrefixes(BoundStatement& statement,
                                main::ClientContext& context, Binder* binder);
// The same pass as a route of the longest rewrite order (rewrite_order.h).
FillPrePassRoute prepareComputationPrefixesRoute(BoundStatement& statement,
                                                 main::ClientContext& context,
                                                 Binder* binder);
}  // namespace neug::binder
