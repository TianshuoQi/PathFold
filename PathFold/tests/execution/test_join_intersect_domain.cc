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

#include "neug/execution/execute/ops/retrieve/join.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/join.h"
#include "neug/main/neug_db.h"
#include <cstdlib>

namespace neug::execution::test {
namespace {
physical::Join eligible() {
  physical::Join join;
  join.set_join_kind(physical::Join_JoinKind_INNER);
  join.add_left_keys()->mutable_tag()->set_id(14);
  join.add_right_keys()->mutable_tag()->set_id(4);
  join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_scan();
  auto* intersect = join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_intersect();
  intersect->set_key(4);
  for (int source : {8, 9}) {
    auto* plan = intersect->add_sub_plans()->add_plan();
    auto* edge = plan->mutable_opr()->mutable_edge();
    edge->mutable_v_tag()->set_value(source);
    edge->mutable_alias()->set_value(4);
    edge->set_direction(physical::EdgeExpand_Direction_IN);
    edge->set_expand_opt(physical::EdgeExpand_ExpandOpt_VERTEX);
    auto* graph_type = plan->add_meta_data()->mutable_type()->mutable_graph_type();
    graph_type->set_element_opt(::common::GraphDataType_GraphElementOpt_EDGE);
    auto* label = graph_type->add_graph_data_type()->mutable_label();
    label->set_label(2);
    label->mutable_src_label()->set_value(3);
    label->mutable_dst_label()->set_value(1);
  }
  return join;
}
auto* edge(physical::Join& join) {
  return join.mutable_right_plan()->mutable_plan(1)->mutable_opr()
      ->mutable_intersect()->mutable_sub_plans(0)->mutable_plan(0)
      ->mutable_opr()->mutable_edge();
}
}

TEST(JoinIntersectDomain, MatchesDirectInnerVertexIntersection) {
  auto result = ops::match_join_intersect_domain(eligible());
  ASSERT_TRUE(result);
  EXPECT_EQ(result->left_key, 14);
  EXPECT_EQ(result->output_key, 4);
  EXPECT_EQ(result->label, 3);
}

TEST(JoinIntersectDomain, RejectsOuterAndOtherJoinKinds) {
  for (auto kind : {physical::Join_JoinKind_LEFT_OUTER,
                    physical::Join_JoinKind_SEMI, physical::Join_JoinKind_ANTI}) {
    auto join = eligible(); join.set_join_kind(kind);
    EXPECT_FALSE(ops::match_join_intersect_domain(join));
  }
}

TEST(JoinIntersectDomain, RejectsPredicatesOptionalAndEdgeIdentity) {
  auto join = eligible(); edge(join)->mutable_params()->mutable_predicate();
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
  join = eligible(); edge(join)->set_is_optional(true);
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
  join = eligible(); edge(join)->set_expand_opt(physical::EdgeExpand_ExpandOpt_EDGE);
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
  join = eligible(); edge(join)->set_direction(physical::EdgeExpand_Direction_BOTH);
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
}

TEST(JoinIntersectDomain, RejectsNonterminalIntersectionAndPropertyKeys) {
  auto join = eligible();
  join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_project();
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
  join = eligible(); join.mutable_left_keys(0)->mutable_property()->mutable_key()->set_name("id");
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
  join = eligible(); join.mutable_right_keys(0)->mutable_tag()->set_id(99);
  EXPECT_FALSE(ops::match_join_intersect_domain(join));
}

TEST(JoinIntersectDomain, CollectsDuplicateKeysAndAcceptsEmptyDomain) {
  Context missing;
  EXPECT_FALSE(ops::collect_join_intersect_domain(missing, 14, 3));
  MLVertexColumnBuilder vertices;
  for (auto v : {7, 3, 7, 11}) vertices.push_back_vertex({3, static_cast<vid_t>(v)});
  Context left; left.set(14, vertices.finish());
  auto domain = ops::collect_join_intersect_domain(left, 14, 3);
  ASSERT_TRUE(domain);
  EXPECT_EQ(domain->vertices.size(), 3);
  for (auto v : {3, 7, 11}) EXPECT_TRUE(domain->vertices.contains(v));
  MSVertexColumnBuilder empty(3);
  left = Context();
  left.set(14, empty.finish());
  domain = ops::collect_join_intersect_domain(left, 14, 3);
  ASSERT_TRUE(domain);
  EXPECT_TRUE(domain->vertices.empty());
}

TEST(JoinIntersectDomain, RejectsNullableMixedLabelAndLargeDomains) {
  MSVertexColumnBuilder nullable(3); nullable.push_back_null();
  Context left; left.set(14, nullable.finish());
  EXPECT_FALSE(ops::collect_join_intersect_domain(left, 14, 3));
  MLVertexColumnBuilder mixed;
  mixed.push_back_vertex({3, 7}); mixed.push_back_vertex({4, 7});
  left = Context();
  left.set(14, mixed.finish());
  EXPECT_FALSE(ops::collect_join_intersect_domain(left, 14, 3));
  MSVertexColumnBuilder large(3);
  for (vid_t v = 0; v < 4097; ++v) large.push_back_opt(v);
  left = Context();
  left.set(14, large.finish());
  EXPECT_FALSE(ops::collect_join_intersect_domain(left, 14, 3));
}

// Reuse the independent multigraph fixture generated by probe_bi17_checkpoint.
// This compares the ordinary and restricted operators directly, so compiler
// choice cannot accidentally turn the compatibility test into another plan.
TEST(JoinIntersectDomain, PreservesBothEdgeBagsAndDuplicateLeftJoinKeys) {
  const char* path = std::getenv("NEUG_JOIN_INTERSECT_TEST_DB");
  if (!path) GTEST_SKIP() << "Set the independent multigraph fixture path";
  NeugDB db;
  NeugDBConfig config(path, 1);
  config.mode = DBMode::READ_ONLY;
  config.checkpoint_on_close = false;
  ASSERT_TRUE(db.Open(config));
  StorageReadInterface graph(db.graph(), std::numeric_limits<timestamp_t>::max());
  const auto person = db.schema().get_vertex_label_id("PERSON");
  const auto forum = db.schema().get_vertex_label_id("FORUM");
  const auto member = db.schema().get_edge_label_id("HASMEMBER");
  std::vector<vid_t> people(4), forums(3);
  for (int i = 0; i < 4; ++i)
    ASSERT_TRUE(graph.GetVertexIndex(person, Property::from_int64(i), people[i]));
  for (int i = 0; i < 3; ++i)
    ASSERT_TRUE(graph.GetVertexIndex(forum, Property::from_int64(i), forums[i]));
  EdgeExpandParams first{8, {{forum, person, member}}, 4, Direction::kIn, false};
  EdgeExpandParams second{9, {{forum, person, member}}, 4, Direction::kIn, false};
  // Reverse the two sources too: duplicates must be preserved according to
  // the existing left-set / right-bag contract in either orientation.
  for (bool reverse : {false, true}) {
    MSVertexColumnBuilder a(person), b(person);
    for (auto pair : {std::pair{0,1}, {0,2}, {3,1}, {2,1}, {0,1}}) {
      a.push_back_opt(people[reverse ? pair.second : pair.first]);
      b.push_back_opt(people[reverse ? pair.first : pair.second]);
    }
    Context input; input.set(8, a.finish()); input.set(9, b.finish());
    auto full_input = input;
    auto full = Intersect::Binary_Intersect(graph, ParamsMap(), std::move(full_input),
        EdgeAndNbrPredicate(nullptr,nullptr), EdgeAndNbrPredicate(nullptr,nullptr), first,second,4);
    ASSERT_TRUE(full);
    for (bool empty : {false, true}) {
      MSVertexColumnBuilder keys(forum);
      if (!empty) for (auto id : {0,2,0}) keys.push_back_opt(forums[id]);
      Context left; left.set(14, keys.finish());
      auto domain = ops::collect_join_intersect_domain(left,14,forum);
      ASSERT_TRUE(domain);
      auto restricted_input = input;
      auto restricted = Intersect::Binary_Intersect(graph, ParamsMap(), std::move(restricted_input),
          EdgeAndNbrPredicate(nullptr,nullptr), EdgeAndNbrPredicate(nullptr,nullptr), first,second,4,&*domain);
      ASSERT_TRUE(restricted);
      EXPECT_LT(restricted.value().row_num(), full.value().row_num());
      JoinParams join{{14},{4},JoinKind::kInnerJoin};
      auto left_copy = left; auto full_copy = full.value();
      auto expected = Join::join(std::move(left_copy),std::move(full_copy),join);
      auto actual = Join::join(std::move(left),std::move(restricted.value()),join);
      ASSERT_TRUE(expected); ASSERT_TRUE(actual);
      ASSERT_EQ(actual.value().row_num(),expected.value().row_num());
      for (int alias : {4,8,9,14}) {
        auto x=actual.value().get(alias), y=expected.value().get(alias);
        ASSERT_EQ(x->size(),y->size());
        for (size_t row=0;row<x->size();++row)
          EXPECT_TRUE(x->get_elem(row)==y->get_elem(row));
      }
    }
  }
}
}

namespace neug::execution::test {
namespace {
physical::Join scan_domain_join() {
  physical::Join join;
  join.set_join_kind(physical::Join_JoinKind_LEFT_OUTER);
  join.add_left_keys()->mutable_tag()->set_id(14);
  join.add_right_keys()->mutable_tag()->set_id(4);
  join.add_left_keys()->mutable_tag()->set_id(15);
  join.add_right_keys()->mutable_tag()->set_id(6);
  auto* scan = join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_scan();
  scan->mutable_alias()->set_value(4);
  scan->mutable_params()->add_tables()->set_id(3);
  auto* edge = join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_edge();
  edge->mutable_v_tag()->set_value(4);
  edge->mutable_alias()->set_value(5);
  edge->set_expand_opt(physical::EdgeExpand_ExpandOpt_EDGE);
  auto* vertex = join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_vertex();
  vertex->mutable_tag()->set_value(5);
  vertex->mutable_alias()->set_value(6);
  vertex->set_opt(physical::GetV::END);
  return join;
}
}

TEST(JoinScanDomain, MatchesOnlyInnerOrLeftIndependentEdgeChain) {
  for (auto kind : {physical::Join_JoinKind_LEFT_OUTER, physical::Join_JoinKind_INNER}) {
    auto join = scan_domain_join(); join.set_join_kind(kind);
    auto match = ops::match_join_scan_domain(join);
    ASSERT_TRUE(match);
    EXPECT_EQ(match->left_key, 14);
    EXPECT_EQ(match->scan_alias, 4);
    EXPECT_EQ(match->label, 3);
  }
  auto implicit_head = scan_domain_join();
  implicit_head.mutable_right_plan()->mutable_plan(2)->mutable_opr()
      ->mutable_vertex()->clear_tag();
  EXPECT_TRUE(ops::match_join_scan_domain(implicit_head));
  for (auto kind : {physical::Join_JoinKind_SEMI, physical::Join_JoinKind_ANTI,
                    physical::Join_JoinKind_TIMES}) {
    auto join = scan_domain_join(); join.set_join_kind(kind);
    EXPECT_FALSE(ops::match_join_scan_domain(join));
  }
}

TEST(JoinScanDomain, RejectsFilteringSamplingCountsAndIndexedScans) {
  for (int change = 0; change < 6; ++change) {
    auto join = scan_domain_join();
    auto* scan = join.mutable_right_plan()->mutable_plan(0)->mutable_opr()->mutable_scan();
    switch (change) {
    case 0: scan->mutable_params()->mutable_predicate(); break;
    case 1: scan->mutable_params()->mutable_limit(); break;
    case 2: scan->mutable_params()->set_sample_ratio(0.5); break;
    case 3: scan->set_is_count_only(true); break;
    case 4: scan->mutable_idx_predicate(); break;
    case 5: scan->mutable_params()->add_tables()->set_id(4); break;
    }
    EXPECT_FALSE(ops::match_join_scan_domain(join));
  }
}

TEST(JoinScanDomain, RejectsChangedAliasesPredicatesOptionalAndExtraOperations) {
  for (int change = 0; change < 7; ++change) {
    auto join = scan_domain_join();
    auto* edge = join.mutable_right_plan()->mutable_plan(1)->mutable_opr()->mutable_edge();
    auto* vertex = join.mutable_right_plan()->mutable_plan(2)->mutable_opr()->mutable_vertex();
    switch (change) {
    case 0: edge->mutable_v_tag()->set_value(99); break;
    case 1: edge->set_is_optional(true); break;
    case 2: edge->mutable_params()->mutable_predicate(); break;
    case 3: vertex->mutable_alias()->set_value(4); break;
    case 4: vertex->mutable_params()->mutable_predicate(); break;
    case 5: join.mutable_right_plan()->add_plan()->mutable_opr()->mutable_project(); break;
    case 6: join.mutable_right_keys(0)->mutable_property()->mutable_key()->set_name("id"); break;
    }
    EXPECT_FALSE(ops::match_join_scan_domain(join));
  }
}

TEST(JoinScanDomain, CapsDistinctKeysAndReturnsSortedSetIncludingEmpty) {
  MSVertexColumnBuilder builder(3);
  for (size_t row = 0; row < 10000; ++row) builder.push_back_opt(row % 169);
  Context left; left.set(14, builder.finish());
  auto domain = ops::collect_join_scan_domain(left, 14, 3);
  ASSERT_TRUE(domain); ASSERT_EQ(domain->size(), 169);
  for (size_t i = 0; i < domain->size(); ++i) EXPECT_EQ((*domain)[i], i);
  MSVertexColumnBuilder empty(3); left = Context(); left.set(14, empty.finish());
  domain = ops::collect_join_scan_domain(left, 14, 3);
  ASSERT_TRUE(domain); EXPECT_TRUE(domain->empty());
}

TEST(JoinScanDomain, FallsBackForOptionalMixedLabelMissingAndOversizedKeys) {
  Context left;
  EXPECT_FALSE(ops::collect_join_scan_domain(left, 14, 3));
  MSVertexColumnBuilder optional(3); optional.push_back_null();
  left.set(14, optional.finish());
  EXPECT_FALSE(ops::collect_join_scan_domain(left, 14, 3));
  MLVertexColumnBuilder mixed; mixed.push_back_vertex({3, 0}); mixed.push_back_vertex({4, 0});
  left = Context(); left.set(14, mixed.finish());
  EXPECT_FALSE(ops::collect_join_scan_domain(left, 14, 3));
  MSVertexColumnBuilder large(3);
  for (vid_t i = 0; i < 4097; ++i) large.push_back_opt(i);
  left = Context(); left.set(14, large.finish());
  EXPECT_FALSE(ops::collect_join_scan_domain(left, 14, 3));
}
}
