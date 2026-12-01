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
#include <vector>

#include "neug/compiler/binder/rewriter/rewrite_order.h"

namespace neug::catalog { class FillIndexAuxInfo; class TableCatalogEntry; }
namespace neug::main { class ClientContext; }
namespace neug::binder {
class Binder;
class BoundStatement;
// Read a same-attribute edge subset FILL (e.g. KNOWS edges whose endpoints
// share a country name) in place of the base edge when the query itself
// constrains both endpoints to the same attribute value. All original
// predicates are kept; see the .cpp for the conditions that make it exact.
void rewriteSameAttributeEdges(BoundStatement& statement,
                               main::ClientContext& context, Binder* binder);
// Read a FILL edge holding the DISTINCT endpoint pairs of a simple chain
// (e.g. ROOT_FORUM for REPLYOF*0.. then CONTAINEROF) in place of that chain
// when its inner nodes and rels are private and its part is DISTINCT.
void rewriteDistinctEndpointPaths(BoundStatement& statement,
                                  main::ClientContext& context, Binder* binder);
// Read a per-(group, key) COUNT(*) FILL as SUM in place of an UNWIND of
// distinct groups followed by OPTIONAL MATCH ... count(DISTINCT m). Needs the
// chain's steps functional (schema facts: catalog multiplicity or the dataset
// declaration, e.g. LDBC SNB REPLYOF, CONTAINEROF, HASCREATOR).
void rewritePartitionedCounts(BoundStatement& statement,
                              main::ClientContext& context, Binder* binder);
// Read a NODE FILL holding the key of the node a functional chain reaches
// (e.g. LSQB Q3 Person.countryId) in place of k >= 2 such chains that meet at
// one otherwise unused node: row presence plus equal stored keys.
void rewriteSharedEndpointKeys(BoundStatement& statement,
                               main::ClientContext& context, Binder* binder);
// The four passes above as routes of the longest rewrite order
// (rewrite_order.h): indexes proved once per statement; empty if the pass
// does not apply to this statement.
FillPrePassRoute prepareSameAttributeEdgesRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder);
FillPrePassRoute prepareDistinctEndpointPathsRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder);
FillPrePassRoute preparePartitionedCountsRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder);
FillPrePassRoute prepareSharedEndpointKeysRoute(BoundStatement& statement,
    main::ClientContext& context, Binder* binder);
// The FILL source query of `info`, bound without index rewriting once per
// top-level rewrite and shared by every proof that reads it (callers must not
// modify it). nullptr unless the source is a single QUERY statement.
std::shared_ptr<BoundStatement> boundFillSource(const catalog::FillIndexAuxInfo& info,
                                                main::ClientContext& context);
// Drop the FILL sources bound by the passes above; called once per top-level rewrite.
void resetBoundFillSources();
}
