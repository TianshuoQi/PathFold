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
// Runtime EdgeExpand + GetV fusion of a named edge. Physical plans only; no
// database is opened. Shapes follow BI14 after the BI_PERSON_COUNTRY rewrite:
// a named edge (alias 5) whose far endpoint (alias 6) feeds a non-append
// projection with computed (CASE) mappings.
#include <gtest/gtest.h>

#include <google/protobuf/text_format.h>

#include <string>

#include "neug/execution/execute/ops/retrieve/edge.h"

namespace {

using neug::execution::ops::edge_expand_get_v_fusable;

constexpr const char* kExpandThenGetV = R"pb(
  plan { opr { scan { params { tables { id: 1 } } alias { value: 4 } } } }
  plan {
    opr {
      edge {
        v_tag { value: 4 }
        params { tables { id: 17 } }
        alias { value: 5 }
        expand_opt: EDGE
      }
    }
    meta_data { alias: 5 }
  }
  plan {
    opr {
      vertex {
        opt: END
        params { tables { id: 0 } }
        alias { value: 6 }
      }
    }
    meta_data { alias: 6 }
  }
)pb";

// CASE WHEN <when> THEN 1 ELSE 0 END as a single mapping.
std::string CaseMapping(const std::string& when, bool append = false) {
  return std::string("plan { opr { project { ") +
         (append ? "is_append: true " : "") +
         "mappings { expr { operators { case { when_then_expressions { "
         "when_expression { " + when + " } "
         "then_result_expression { operators { const { i64: 1 } } } } "
         "else_result_expression { operators { const { i64: 0 } } } } } } "
         "alias { value: 7 } } } } }";
}

std::string PropertyOf(int tag, const std::string& key) {
  return "operators { var { tag { id: " + std::to_string(tag) +
         " } property { key { name: \"" + key + "\" } } } } "
         "operators { logical: EQ } operators { const { str: \"Canada\" } }";
}

bool Fusable(const std::string& projection) {
  physical::PhysicalPlan plan;
  EXPECT_TRUE(google::protobuf::TextFormat::ParseFromString(
      std::string(kExpandThenGetV) + projection, &plan));
  return edge_expand_get_v_fusable(plan, 1, plan.plan(1).meta_data(0));
}

TEST(EdgeExpandGetVFusion, NamedEdgeUnreadByComputedProjectionFuses) {
  // Only the far endpoint is read, inside CASE: the edge column is dead.
  EXPECT_TRUE(Fusable(CaseMapping(PropertyOf(6, "name"))));
}

TEST(EdgeExpandGetVFusion, NamedEdgeUnreadByPlainProjectionFuses) {
  EXPECT_TRUE(Fusable(
      "plan { opr { project { mappings { expr { operators { var { tag { id: 6 "
      "} } } } alias { value: 7 } } } } }"));
}

TEST(EdgeExpandGetVFusion, EdgePropertyInsideCaseKeepsEdge) {
  EXPECT_FALSE(Fusable(CaseMapping(PropertyOf(5, "creationDate"))));
}

TEST(EdgeExpandGetVFusion, EdgeIdentityInsideFunctionKeepsEdge) {
  // id(r) / startNode(r): the edge value itself is a function argument.
  EXPECT_FALSE(Fusable(CaseMapping(
      "operators { udf_func { name: \"gs.function.startNode\" parameters { "
      "operators { var { tag { id: 5 } } } } } } "
      "operators { logical: ISNULL }")));
}

TEST(EdgeExpandGetVFusion, PlainEdgeMappingKeepsEdge) {
  EXPECT_FALSE(Fusable(
      "plan { opr { project { mappings { expr { operators { var { tag { id: 5 "
      "} } } } alias { value: 7 } } } } }"));
}

TEST(EdgeExpandGetVFusion, AppendProjectionKeepsEdge) {
  // An appending projection keeps the edge column alive for later readers.
  EXPECT_FALSE(Fusable(CaseMapping(PropertyOf(6, "name"), /*append=*/true)));
}

TEST(EdgeExpandGetVFusion, NamedEdgeWithoutProjectionKeepsEdge) {
  EXPECT_FALSE(Fusable(
      "plan { opr { group_by { mappings { key { tag { id: 6 } } alias { "
      "value: 7 } } } } }"));
}

}  // namespace
