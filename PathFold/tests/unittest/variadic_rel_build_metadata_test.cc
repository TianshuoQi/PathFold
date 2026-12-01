/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include <gtest/gtest.h>

#include <cstdint>
#include <limits>
#include <string>

#include "neug/execution/execute/ops/retrieve/variadic_rel_build.h"
#include "neug/storages/graph/schema.h"

namespace {

using neug::DataType;
using neug::DataTypeId;
using neug::Schema;
using neug::execution::ContextMeta;
using neug::execution::ops::VariadicRelBuildOprBuilder;

constexpr int kScanAlias = 1;
constexpr int kPathAlias = 2;
constexpr int kVertexAlias = 3;
constexpr int kSourceOutputAlias = 10;
constexpr int kDestinationOutputAlias = 11;

Schema makeSchema(const std::string& post_key = "id",
                  const DataType& post_key_type = DataType::INT64) {
  Schema schema;
  schema.AddVertexLabel("Comment", {DataType::INT64}, {"value"},
                        {{DataType::INT64, "id", 0}});
  schema.AddVertexLabel("Post", {DataType::INT64}, {"value"},
                        {{post_key_type, post_key, 0}});
  schema.AddEdgeLabel("Comment", "Comment", "ReplyOf", {}, {});
  schema.AddEdgeLabel("Comment", "Post", "ReplyOf", {}, {});
  schema.AddEdgeLabel("Comment", "Post", "RootPost", {}, {});
  schema.AddEdgeLabel("Post", "Post", "RootPost", {}, {});
  schema.AddEdgeLabel("Post", "Comment", "RootPostReverse", {}, {});
  schema.AddEdgeLabel("Post", "Post", "RootPostReverse", {}, {});
  return schema;
}

// Only schema metadata and protobufs are constructed. In particular, this test
// does not create storage, evaluate an operator, or execute a FILL statement.
physical::PhysicalPlan makePlan(const Schema& schema, bool typed_projection,
                                bool reverse_projection = false) {
  physical::PhysicalPlan plan;
  const auto comment = schema.get_vertex_label_id("Comment");
  const auto post = schema.get_vertex_label_id("Post");
  const auto reply = schema.get_edge_label_id("ReplyOf");

  auto* scan = plan.add_plan()->mutable_opr()->mutable_scan();
  scan->set_scan_opt(physical::Scan_ScanOpt_VERTEX);
  scan->mutable_alias()->set_value(kScanAlias);
  scan->mutable_params()->add_tables()->set_id(comment);
  scan->mutable_params()->add_tables()->set_id(post);

  auto* path_op = plan.add_plan();
  auto* path = path_op->mutable_opr()->mutable_path();
  path->mutable_start_tag()->set_value(kScanAlias);
  path->mutable_alias()->set_value(kPathAlias);
  path->set_path_opt(physical::PathExpand_PathOpt_ARBITRARY);
  path->set_result_opt(physical::PathExpand_ResultOpt_ALL_V);
  path->mutable_hop_range()->set_lower(0);
  path->mutable_hop_range()->set_upper(std::numeric_limits<int32_t>::max());
  auto* expand = path->mutable_base()->mutable_edge_expand();
  expand->mutable_v_tag()->set_value(kScanAlias);
  expand->set_direction(physical::EdgeExpand_Direction_OUT);
  expand->set_expand_opt(physical::EdgeExpand_ExpandOpt_VERTEX);
  expand->mutable_params()->add_tables()->set_id(reply);
  auto* recursive_type =
      path_op->add_meta_data()->mutable_type()->mutable_graph_type();
  recursive_type->set_element_opt(common::GraphDataType_GraphElementOpt_PATH);
  for (auto destination : {comment, post}) {
    auto* label = recursive_type->add_graph_data_type()->mutable_label();
    label->set_label(reply);
    label->mutable_src_label()->set_value(comment);
    label->mutable_dst_label()->set_value(destination);
  }

  auto* vertex = plan.add_plan()->mutable_opr()->mutable_vertex();
  vertex->mutable_tag()->set_value(kPathAlias);
  vertex->set_opt(physical::GetV_VOpt_END);
  vertex->mutable_alias()->set_value(kVertexAlias);
  vertex->mutable_params()->add_tables()->set_id(post);

  auto* project = plan.add_plan()->mutable_opr()->mutable_project();
  for (int position = 0; position < 2; ++position) {
    auto* mapping = project->add_mappings();
    mapping->mutable_alias()->set_value(
        position == 0 ? kSourceOutputAlias : kDestinationOutputAlias);
    auto* variable = mapping->mutable_expr()->add_operators()->mutable_var();
    const bool is_scan = (position == 0) != reverse_projection;
    variable->mutable_tag()->set_id(is_scan ? kScanAlias : kVertexAlias);
    if (!typed_projection) {
      variable->mutable_property()->mutable_key()->set_name("id");
    }
  }

  auto* dedup = plan.add_plan()->mutable_opr()->mutable_dedup();
  dedup->add_keys()->mutable_tag()->set_id(kSourceOutputAlias);
  dedup->add_keys()->mutable_tag()->set_id(kDestinationOutputAlias);

  auto* load = plan.add_plan()->mutable_opr()->mutable_load_edge();
  auto* edge_type = load->mutable_edge_type();
  edge_type->mutable_type_name()->set_name(
      reverse_projection ? "RootPostReverse" : "RootPost");
  edge_type->mutable_src_type_name()->set_name(reverse_projection ? "Post"
                                                                  : "Comment");
  edge_type->mutable_dst_type_name()->set_name(reverse_projection ? "Comment"
                                                                  : "Post");
  for (int alias : {kSourceOutputAlias, kDestinationOutputAlias}) {
    auto* mapping = load->add_property_mappings();
    mapping->mutable_property()->mutable_key()->set_name("id");
    mapping->mutable_data()
        ->add_operators()
        ->mutable_var()
        ->mutable_tag()
        ->set_id(alias);
  }
  return plan;
}

void expectFastPath(const Schema& schema, const physical::PhysicalPlan& plan) {
  VariadicRelBuildOprBuilder builder;
  auto result = builder.Build(schema, ContextMeta{}, plan, 0);
  ASSERT_TRUE(result.has_value());
  ASSERT_NE(result.value().first, nullptr);
  EXPECT_EQ(result.value().first->get_operator_name(),
            "BuildVariadicRelIndexOpr");
  const auto& metadata = result.value().second;
  ASSERT_TRUE(metadata.exist(kSourceOutputAlias));
  ASSERT_TRUE(metadata.exist(kDestinationOutputAlias));
  EXPECT_EQ(metadata.columns().size(), 2);
  EXPECT_EQ(metadata.get(kSourceOutputAlias), DataType(DataTypeId::kVertex));
  EXPECT_EQ(metadata.get(kDestinationOutputAlias),
            DataType(DataTypeId::kVertex));
}

void expectFallback(const Schema& schema, const physical::PhysicalPlan& plan) {
  VariadicRelBuildOprBuilder builder;
  auto result = builder.Build(schema, ContextMeta{}, plan, 0);
  ASSERT_TRUE(result.has_value());
  EXPECT_EQ(result.value().first, nullptr);
  EXPECT_TRUE(result.value().second.columns().empty());
}

TEST(VariadicRelBuildMetadata, ScalarPrimaryKeysKeepFastPathInBothOrders) {
  const auto schema = makeSchema();
  for (bool reverse : {false, true}) {
    SCOPED_TRACE(reverse);
    expectFastPath(schema, makePlan(schema, false, reverse));
  }
}

TEST(VariadicRelBuildMetadata, TypedVerticesKeepFastPathInBothOrders) {
  const auto schema = makeSchema();
  for (bool reverse : {false, true}) {
    SCOPED_TRACE(reverse);
    expectFastPath(schema, makePlan(schema, true, reverse));
  }
}

TEST(VariadicRelBuildMetadata, OnlyTypedVerticesMayIgnorePrimaryKeyNames) {
  const auto schema = makeSchema("post_id");
  for (bool reverse : {false, true}) {
    SCOPED_TRACE(reverse);
    expectFastPath(schema, makePlan(schema, true, reverse));
    expectFallback(schema, makePlan(schema, false, reverse));
  }
}

TEST(VariadicRelBuildMetadata, TypedVerticesRetainPrimaryKeyTypeCheck) {
  const auto schema = makeSchema("id", DataType::VARCHAR);
  for (bool typed : {false, true}) {
    for (bool reverse : {false, true}) {
      SCOPED_TRACE(typed);
      SCOPED_TRACE(reverse);
      expectFallback(schema, makePlan(schema, typed, reverse));
    }
  }
}

TEST(VariadicRelBuildMetadata, NonPrimaryKeyProjectionFallsBack) {
  const auto schema = makeSchema();
  auto plan = makePlan(schema, false);
  plan.mutable_plan(3)
      ->mutable_opr()
      ->mutable_project()
      ->mutable_mappings(0)
      ->mutable_expr()
      ->mutable_operators(0)
      ->mutable_var()
      ->mutable_property()
      ->mutable_key()
      ->set_name("value");
  expectFallback(schema, plan);
}

TEST(VariadicRelBuildMetadata, ProjectionMustNameAnActualEndpoint) {
  const auto schema = makeSchema();
  for (bool typed : {false, true}) {
    SCOPED_TRACE(typed);
    auto plan = makePlan(schema, typed);
    plan.mutable_plan(3)
        ->mutable_opr()
        ->mutable_project()
        ->mutable_mappings(0)
        ->mutable_expr()
        ->mutable_operators(0)
        ->mutable_var()
        ->mutable_tag()
        ->set_id(kPathAlias);
    expectFallback(schema, plan);
  }
}

TEST(VariadicRelBuildMetadata, DedupMustCoverBothEndpointKeys) {
  const auto schema = makeSchema();
  for (bool typed : {false, true}) {
    SCOPED_TRACE(typed);
    auto plan = makePlan(schema, typed);
    auto* dedup = plan.mutable_plan(4)->mutable_opr()->mutable_dedup();
    // Two entries naming only the first endpoint still omit the second key.
    dedup->mutable_keys(1)->mutable_tag()->set_id(kSourceOutputAlias);
    expectFallback(schema, plan);
    dedup->mutable_keys()->RemoveLast();
    expectFallback(schema, plan);
  }
}

TEST(VariadicRelBuildMetadata, LoadMappingsMustPreserveEndpointOrder) {
  const auto schema = makeSchema();
  for (bool typed : {false, true}) {
    SCOPED_TRACE(typed);
    auto plan = makePlan(schema, typed);
    plan.mutable_plan(5)
        ->mutable_opr()
        ->mutable_load_edge()
        ->mutable_property_mappings(0)
        ->mutable_data()
        ->mutable_operators(0)
        ->mutable_var()
        ->mutable_tag()
        ->set_id(kDestinationOutputAlias);
    expectFallback(schema, plan);
  }
}

}  // namespace
