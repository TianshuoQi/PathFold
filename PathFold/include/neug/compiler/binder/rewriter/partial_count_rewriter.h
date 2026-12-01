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

#include "neug/compiler/binder/rewriter/rewrite_order.h"

namespace neug::main { class ClientContext; }
namespace neug::binder {
class Binder;
class BoundStatement;
class BoundRegularQuery;
// Use a ready one-label COUNT index while retaining the original OPTIONAL
// expansion for every other label of an already bound union-label anchor.
void rewritePartialCounts(BoundStatement& statement,
                          main::ClientContext& context, Binder* binder);
// Whether some query part has an OPTIONAL MATCH shape one of the partial-count
// rules can consume; checked before any FILL source is bound (exposed for tests).
bool hasPartialCountCandidate(const BoundRegularQuery& regular);
// The same pass as a route of the longest rewrite order (rewrite_order.h).
FillPrePassRoute preparePartialCountsRoute(BoundStatement& statement,
                                           main::ClientContext& context, Binder* binder);
}
