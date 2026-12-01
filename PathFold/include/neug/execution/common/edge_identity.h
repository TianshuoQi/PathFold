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

#include "neug/execution/common/types/graph_types.h"

namespace neug {
class StorageReadInterface;
struct NbrIterator;
namespace execution {

// Normalize a visible relationship to the canonical outgoing-CSR identity
// used by PhysicalEdgeIdentity. Incoming and outgoing payload pointers are
// addresses in different CSRs and are not interchangeable entity identifiers.
// The implementation indexes each needed adjacency once per expansion rather
// than rescanning it for every repeated binding.
class CanonicalEdgeIdentityResolver {
 public:
  explicit CanonicalEdgeIdentityResolver(const StorageReadInterface& graph);
  ~CanonicalEdgeIdentityResolver();
  int32_t outgoing_offset(const LabelTriplet& label, vid_t src, vid_t dst,
                          Direction direction, const NbrIterator& edge);
  // Resolve both physical locations before a mutation. A bound relationship
  // must never fall back to deleting every edge with the same endpoints.
  void complete_offsets(EdgeRecord& edge);

 private:
  struct Impl;
  const StorageReadInterface& graph_;
  std::unique_ptr<Impl> impl_;
};

// [merge] While active on this thread, incoming expansions keep the incoming
// offset and leave the outgoing offset unknown (-1), as develop did, instead
// of resolving the canonical outgoing identity, which indexes each reached
// source's whole outgoing list. Only for pipelines whose results provably
// never observe relationship identity (anchored FILL aggregations keyed by
// vertices, see PatternMaterializedIndex). Equality and DISTINCT readers
// that meet an unknown outgoing offset still resolve it from the graph, and
// complete_offsets() always resolves.
class ScopedIncomingEdgeIdentityElision {
 public:
  explicit ScopedIncomingEdgeIdentityElision(bool enable);
  ~ScopedIncomingEdgeIdentityElision();
  ScopedIncomingEdgeIdentityElision(const ScopedIncomingEdgeIdentityElision&) = delete;
  ScopedIncomingEdgeIdentityElision& operator=(const ScopedIncomingEdgeIdentityElision&) = delete;
  static bool active();

 private:
  bool previous_;
};

}  // namespace execution
}  // namespace neug
