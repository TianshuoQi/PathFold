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
#include <cstdint>
#include <functional>
#include <set>
#include <string>
#include <string_view>
#include <string_view>

namespace neug {
namespace catalog {
class FillIndexAuxInfo;
class IndexCatalogEntry;
}  // namespace catalog
namespace binder {
class Binder;
class NormalizedSingleQuery;

// Order of the FILL rewrite routes (gap item 19, paper Algorithm 1), for
// read-only statements: stage by stage, every route competes in one loop.
// Each round tries the index path lengths from the longest down; for one
// length it tries the routes in table order, each admitting only indexes of
// that length and rewriting only the current stage. The first route that
// commits ends the round, and the next round starts again from the longest
// length on the rewritten stage. So each round applies an applicable
// embedding with the longest index path, ties broken in the former fixed
// order. Statements with updates keep that fixed order: the pre-passes, then
// the whole-query strategies, then the per-MATCH candidates (their indexed
// SET routes are outside Algorithm 1).

// len(P_I): the number of pattern edges of the index path. A regular
// (variable-length) edge counts 1, as in the paper (Sec. 2).
size_t fillIndexPathLength(const catalog::FillIndexAuxInfo& info);

// What the route being tried may use. Inactive: everything (legacy order,
// and rewrites nested in source-query binding).
struct RouteAdmission {
  bool active = false;
  // Admitted lengths: one length, or several for one call of the per-MATCH
  // route (which tries its indexes longest first) over lengths at which no
  // other route competes.
  std::set<size_t> lengths;
  uint32_t part = 0;
  const NormalizedSingleQuery* query = nullptr;
};
inline thread_local RouteAdmission routeAdmission;

bool admitsIndex(const catalog::IndexCatalogEntry& entry);
inline bool admitsIndexLength(size_t length) {
  return !routeAdmission.active || routeAdmission.lengths.contains(length);
}
inline bool admitsQueryPart(size_t part) {
  return !routeAdmission.active || routeAdmission.part == part;
}
inline bool admitsSingleQuery(const NormalizedSingleQuery& query) {
  return !routeAdmission.active || routeAdmission.query == &query;
}

class ScopedRouteAdmission {
 public:
  ScopedRouteAdmission(std::set<size_t> lengths, uint32_t part,
                       const NormalizedSingleQuery& query)
      : saved_(routeAdmission) {
    routeAdmission = RouteAdmission{true, std::move(lengths), part, &query};
  }
  ~ScopedRouteAdmission() { routeAdmission = saved_; }
  ScopedRouteAdmission(const ScopedRouteAdmission&) = delete;
  ScopedRouteAdmission& operator=(const ScopedRouteAdmission&) = delete;

 private:
  RouteAdmission saved_;
};

// A rewrite nested in source-query binding starts with no admission.
class SuspendedRouteAdmission {
 public:
  SuspendedRouteAdmission() : saved_(routeAdmission) {
    routeAdmission = RouteAdmission{};
  }
  ~SuspendedRouteAdmission() { routeAdmission = saved_; }
  SuspendedRouteAdmission(const SuspendedRouteAdmission&) = delete;
  SuspendedRouteAdmission& operator=(const SuspendedRouteAdmission&) = delete;

 private:
  RouteAdmission saved_;
};

// Search mode (replay cursor): a route offers each substitution as a choice
// after its last check and before its first mutation; without a replay it
// accepts, so greedy mode is unchanged. One route invocation is one search
// choice: whether the route applies, not how. An invocation offers only its
// first substitution. If the cursor accepts it, the invocation's later
// substitutions follow without a choice of their own; if not, the invocation
// offers nothing more. Otherwise the search branches on every substitution
// and every order of them (BI14: four OPTIONAL count presences, each by a
// forward or a reverse index). Each route entry point opens a scope; nested
// scopes join the outer one. Outside a scope every substitution is a choice.
struct RouteInvocation {
  int depth = 0;
  bool offered = false;
  bool accepted = false;
};
inline thread_local RouteInvocation routeInvocation;
class ScopedRouteInvocation {
 public:
  ScopedRouteInvocation() {
    if (routeInvocation.depth++ == 0) routeInvocation = {1, false, false};
  }
  ~ScopedRouteInvocation() {
    if (--routeInvocation.depth == 0) routeInvocation = {};
  }
  ScopedRouteInvocation(const ScopedRouteInvocation&) = delete;
  ScopedRouteInvocation& operator=(const ScopedRouteInvocation&) = delete;
};

// route names the rewrite stage (FILL_ROUTE_CHOICE, VLOG 1); choice is the
// route's own replay key.
bool acceptRouteChoice(Binder& binder, std::string_view route,
                       const std::string& choice);

// A pre-pass prepared for the longest order: its indexes are proved once per
// statement, and each call rewrites only the admitted stage of the admitted
// branch with indexes of an admitted length. Empty: the pass does not apply.
struct FillPrePassRoute {
  std::function<void(NormalizedSingleQuery&)> apply;
  std::set<size_t> lengths;  // len(P_I) of the indexes it may use
  explicit operator bool() const { return static_cast<bool>(apply); }
};

}  // namespace binder
}  // namespace neug
