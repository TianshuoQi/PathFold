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
#include <gtest/gtest.h>

#include <functional>
#include <utility>

#include "neug/compiler/common/pattern_ir.h"

namespace neug::common {
namespace {

RelInfo makeRel(size_t src, size_t dst, EdgeType edgeType,
                common::oid_t label) {
  RelInfo rel;
  rel.srcNodeIdx = src;
  rel.dstNodeIdx = dst;
  rel.edgeType = edgeType;
  rel.relType = QueryRelType::NON_RECURSIVE;
  rel.relLabels = {label};
  return rel;
}

PatternIR makePattern(size_t nodeCount, std::vector<RelInfo> rels) {
  PatternIR pattern;
  pattern.nodesInfo.reserve(nodeCount);
  for (size_t i = 0; i < nodeCount; ++i) {
    pattern.nodesInfo.emplace_back(std::vector<common::oid_t>{1});
  }
  for (const auto& rel : rels) {
    auto adjacent = AdjacentInfo{rel.dstNodeIdx, rel.relLabels};
    auto reverse = AdjacentInfo{rel.srcNodeIdx, rel.relLabels};
    if (rel.edgeType == EdgeType::UNDIRECTED) {
      pattern.nodesInfo[rel.srcNodeIdx].undirected.push_back(adjacent);
      pattern.nodesInfo[rel.dstNodeIdx].undirected.push_back(reverse);
    } else {
      pattern.nodesInfo[rel.srcNodeIdx].outgoing.push_back(adjacent);
      pattern.nodesInfo[rel.dstNodeIdx].incoming.push_back(reverse);
    }
  }
  pattern.relsInfo = std::move(rels);
  return pattern;
}

TEST(PatternIRTest, DirectedIndexMatchesUndirectedQueryEdge) {
  auto query = makePattern(2, {makeRel(0, 1, EdgeType::UNDIRECTED, 10)});
  auto index = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 10)});

  // An undirected query edge serves a directed index edge only with
  // direction compensation, which is off by default since 00c9a974.
  auto [matched, _] = PatternIR::findMatch(query, index, "directed_fill", true);

  EXPECT_TRUE(matched);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 0);
}

TEST(PatternIRTest, IndexMatchesSubgraphOfLargerQuery) {
  auto query = makePattern(
      3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
          makeRel(1, 2, EdgeType::OUTGOING, 20)});
  auto index = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 20)});

  auto [matched, _] = PatternIR::findMatch(query, index, "subgraph_fill");

  EXPECT_TRUE(matched);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 1);
}

TEST(PatternIRTest, EarlyRejectionClearsPreviousMatches) {
  auto query = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 10)});
  auto index = query;
  ASSERT_TRUE(PatternIR::findMatch(query, index, "first").first);
  index.nodesInfo[1].nodeLabels = {2};
  EXPECT_FALSE(PatternIR::findMatch(query, index, "missing_label").first);
  for (const auto* pattern : {&query, &index}) {
    for (const auto& node : pattern->nodesInfo) {
      EXPECT_EQ(node.matchedIdx, UINT64_MAX);
      EXPECT_TRUE(node.indexName.empty());
    }
    for (const auto& rel : pattern->relsInfo) {
      EXPECT_EQ(rel.matchedIdx, UINT64_MAX);
      EXPECT_TRUE(rel.indexName.empty());
    }
  }
}

TEST(PatternIRTest, UnionLabelsRemainOrderIndependent) {
  auto query = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 10)});
  query.nodesInfo[0].nodeLabels = {2, 1};
  auto index = query;
  index.nodesInfo[0].nodeLabels = {1, 2};
  EXPECT_TRUE(PatternIR::findMatch(query, index, "union_labels").first);
  index.nodesInfo[0].nodeLabels = {1};
  EXPECT_FALSE(PatternIR::findMatch(query, index, "partial_union").first);
}

TEST(PatternIRTest, EarlySizeRejectionClearsPreviousMatches) {
  auto query = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 10)});
  auto index = query;
  ASSERT_TRUE(PatternIR::findMatch(query, index, "first").first);
  index.relsInfo.push_back(makeRel(1, 0, EdgeType::OUTGOING, 20));
  EXPECT_FALSE(PatternIR::findMatch(query, index, "too_many_edges").first);
  EXPECT_EQ(query.nodesInfo[0].matchedIdx, UINT64_MAX);
  EXPECT_EQ(query.relsInfo[0].matchedIdx, UINT64_MAX);
  index.relsInfo.pop_back();
  index.nodesInfo.emplace_back(std::vector<common::oid_t>{1});
  EXPECT_FALSE(PatternIR::findMatch(query, index, "too_many_nodes").first);
}


// R4d: path indexes are embedded by following P_I without backtracking
// (paper Algorithm 1, note (1)); other patterns keep the backtracking search.

TEST(PatternIRPathTest, DirectedPathMatches) {
  auto query = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 20)});
  auto index = query;
  auto [matched, start] = PatternIR::findMatch(query, index, "path");
  EXPECT_TRUE(matched);
  EXPECT_EQ(start, 0u);
  for (size_t i = 0; i < 3; ++i) EXPECT_EQ(index.nodesInfo[i].matchedIdx, i);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 0u);
  EXPECT_EQ(index.relsInfo[1].matchedIdx, 1u);
}

TEST(PatternIRPathTest, BranchingFromBothEndsGivesNoMatch) {
  // a1, a2 -R-> b -R-> c1, c2: from either end of a -R-> b -R-> c the step
  // at b has two candidates, so no adequate embedding exists.
  auto query = makePattern(5, {makeRel(0, 2, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 10),
                               makeRel(2, 3, EdgeType::OUTGOING, 10),
                               makeRel(2, 4, EdgeType::OUTGOING, 10)});
  auto index = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 10)});
  EXPECT_FALSE(PatternIR::findMatch(query, index, "branching").first);
  EXPECT_FALSE(PatternIR::findMatch(query, index, "branching",
                                    std::function<bool()>([] { return true; })).first);
}

TEST(PatternIRPathTest, BranchingAtTheSourceEndIsFoundFromTheOtherEnd) {
  // The hetionet shape of the census (branch_bwd only): the walk from the
  // index source a branches (two R edges), the walk from c does not.
  auto query = makePattern(4, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(0, 2, EdgeType::OUTGOING, 10),
                               makeRel(1, 3, EdgeType::OUTGOING, 20)});
  query.nodesInfo[3].nodeLabels = {2};
  auto index = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 20)});
  index.nodesInfo[2].nodeLabels = {2};
  auto [matched, start] = PatternIR::findMatch(query, index, "other_end");
  ASSERT_TRUE(matched);
  EXPECT_EQ(start, 0u);
  EXPECT_EQ(index.nodesInfo[0].matchedIdx, 0u);
  EXPECT_EQ(index.nodesInfo[1].matchedIdx, 1u);
  EXPECT_EQ(index.nodesInfo[2].matchedIdx, 3u);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 0u);
  EXPECT_EQ(index.relsInfo[1].matchedIdx, 2u);
}

TEST(PatternIRPathTest, AcceptSeesEachStartInTurn) {
  // Two disjoint R edges; accept rejects the first mapping.
  auto query = makePattern(4, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(2, 3, EdgeType::OUTGOING, 10)});
  auto index = makePattern(2, {makeRel(0, 1, EdgeType::OUTGOING, 10)});
  size_t offered = 0;
  auto [matched, start] = PatternIR::findMatch(
      query, index, "accept", std::function<bool()>([&] { return ++offered == 2; }));
  ASSERT_TRUE(matched);
  EXPECT_EQ(offered, 2u);
  EXPECT_EQ(start, 2u);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 1u);
  EXPECT_EQ(query.nodesInfo[0].matchedIdx, UINT64_MAX);
}

TEST(PatternIRPathTest, UndirectedQueryEdgeWalksEitherWay) {
  // Undirected b - c serves the directed index edge in either orientation
  // (with direction compensation, as the per-MATCH route allows it).
  auto query = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(2, 1, EdgeType::UNDIRECTED, 20)});
  auto index = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 20)});
  auto [matched, _] = PatternIR::findMatch(query, index, "undirected", true);
  ASSERT_TRUE(matched);
  EXPECT_EQ(index.nodesInfo[2].matchedIdx, 2u);
  EXPECT_EQ(index.relsInfo[1].matchedIdx, 1u);
}

TEST(PatternIRPathTest, ClosureEdgeCountsAsOneEdge) {
  auto closure = makeRel(1, 2, EdgeType::OUTGOING, 20);
  closure.relType = QueryRelType::VARIABLE_LENGTH_WALK;
  auto query = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10), closure});
  auto index = query;
  auto [matched, _] = PatternIR::findMatch(query, index, "closure");
  ASSERT_TRUE(matched);
  EXPECT_EQ(index.relsInfo[1].matchedIdx, 1u);
}

TEST(PatternIRPathTest, NonPathIndexStillMatches) {
  // A triangle is not a path: the backtracking search still embeds it
  // (logged once as FILL_EMBED_NON_PATH).
  auto triangle = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                                  makeRel(1, 2, EdgeType::OUTGOING, 10),
                                  makeRel(2, 0, EdgeType::OUTGOING, 10)});
  auto query = triangle;
  EXPECT_TRUE(PatternIR::findMatch(query, triangle, "triangle").first);
  auto query2 = triangle;
  auto index2 = triangle;
  EXPECT_TRUE(PatternIR::findMatch(query2, index2, "triangle",
                                   std::function<bool()>([] { return true; })).first);
}

TEST(PatternIRPathTest, HostEdgeClosureFollowsInteractionPath) {
  auto index = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 11),
                               makeRel(0, 2, EdgeType::OUTGOING, 20)});
  auto query = makePattern(3, {makeRel(0, 1, EdgeType::OUTGOING, 10),
                               makeRel(1, 2, EdgeType::OUTGOING, 11),
                               makeRel(0, 2, EdgeType::OUTGOING, 20),
                               makeRel(0, 2, EdgeType::OUTGOING, 20)});
  const auto [matched, ignored] = PatternIR::findMatch(
      query, index, "host_closure", [&] {
        return index.relsInfo[2].matchedIdx == 3;
      }, false, 2);
  (void)ignored;
  ASSERT_TRUE(matched);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 0u);
  EXPECT_EQ(index.relsInfo[1].matchedIdx, 1u);
  EXPECT_EQ(index.relsInfo[2].matchedIdx, 3u);
}

// Edge-keyed index (P, K, F), shaped like BI14's case indexes:
// K = a-[10]->b, P = a<-[20]-c-[30]->m-[20]->b. P_I = P + K is a cycle.
PatternIR edgeKeyedIndex(EdgeType hostType = EdgeType::OUTGOING) {
  auto host = makeRel(0, 1, hostType, 10);
  host.uniqName = "knows";
  auto index = makePattern(4, {host, makeRel(2, 0, EdgeType::OUTGOING, 20),
                               makeRel(2, 3, EdgeType::OUTGOING, 30),
                               makeRel(3, 1, EdgeType::OUTGOING, 20)});
  index.hostRelUniqName = "knows";
  return index;
}

PatternIR edgeKeyedQuery(RelInfo host) {
  return makePattern(4, {host, makeRel(2, 0, EdgeType::OUTGOING, 20),
                         makeRel(2, 3, EdgeType::OUTGOING, 30),
                         makeRel(3, 1, EdgeType::OUTGOING, 20)});
}

TEST(PatternIREdgeKeyedTest, WalksPathThenChecksHostEdge) {
  auto index = edgeKeyedIndex();
  auto query = edgeKeyedQuery(makeRel(0, 1, EdgeType::OUTGOING, 10));
  auto [matched, _] = PatternIR::findMatch(query, index, "edge_keyed");
  ASSERT_TRUE(matched);
  for (size_t r = 0; r < index.relsInfo.size(); ++r)
    EXPECT_EQ(index.relsInfo[r].matchedIdx, r);
  EXPECT_EQ(index.nodesInfo[0].matchedIdx, 0u);
  EXPECT_EQ(index.nodesInfo[1].matchedIdx, 1u);
}

TEST(PatternIREdgeKeyedTest, DeclinesWhenHostEdgeIsMissingBetweenEndImages) {
  // P embeds, but the only host-labelled edge joins a's image to m's image,
  // not to b's image: the walk must decline from both ends.
  auto index = edgeKeyedIndex();
  auto query = edgeKeyedQuery(makeRel(0, 3, EdgeType::OUTGOING, 10));
  EXPECT_FALSE(PatternIR::findMatch(query, index, "edge_keyed_missing").first);
  auto index2 = edgeKeyedIndex();
  auto query2 = edgeKeyedQuery(makeRel(0, 3, EdgeType::OUTGOING, 10));
  EXPECT_FALSE(PatternIR::findMatch(query2, index2, "edge_keyed_missing",
                                    std::function<bool()>([] { return true; }))
                   .first);
}

TEST(PatternIREdgeKeyedTest, HostEdgeRespectsDirection) {
  auto index = edgeKeyedIndex();
  auto reversed = edgeKeyedQuery(makeRel(1, 0, EdgeType::OUTGOING, 10));
  EXPECT_FALSE(PatternIR::findMatch(reversed, index, "edge_keyed_dir", true).first);
  // An undirected query edge serves the directed host edge either way.
  auto undirected = edgeKeyedQuery(makeRel(1, 0, EdgeType::UNDIRECTED, 10));
  EXPECT_TRUE(PatternIR::findMatch(undirected, index, "edge_keyed_dir", true).first);
  EXPECT_EQ(index.relsInfo[0].matchedIdx, 0u);
}

TEST(PatternIREdgeKeyedTest, UndirectedHostEdgeMatchesEitherOrientation) {
  for (auto [src, dst] : {std::pair<size_t, size_t>{0, 1}, {1, 0}}) {
    auto index = edgeKeyedIndex(EdgeType::UNDIRECTED);
    auto query = edgeKeyedQuery(makeRel(src, dst, EdgeType::UNDIRECTED, 10));
    EXPECT_TRUE(PatternIR::findMatch(query, index, "edge_keyed_undirected").first)
        << src << "->" << dst;
    // A directed query edge does not serve an undirected host edge.
    auto directedQuery = edgeKeyedQuery(makeRel(src, dst, EdgeType::OUTGOING, 10));
    auto index2 = edgeKeyedIndex(EdgeType::UNDIRECTED);
    EXPECT_FALSE(PatternIR::findMatch(directedQuery, index2, "edge_keyed_undirected",
                                      true).first);
  }
}

TEST(PatternIREdgeKeyedTest, UnmarkedCycleStaysOnTheBacktrackingSearch) {
  auto index = edgeKeyedIndex();
  index.hostRelUniqName.clear();
  auto query = edgeKeyedQuery(makeRel(0, 1, EdgeType::OUTGOING, 10));
  EXPECT_TRUE(PatternIR::findMatch(query, index, "edge_keyed_unmarked").first);
}

}  // namespace
}  // namespace neug::common
