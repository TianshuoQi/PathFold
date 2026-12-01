/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */

#include <gtest/gtest.h>

#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"

namespace neug::execution::test {
namespace {

TEST(ColumnBuilderAppendTest, PreservesVertexOrderAndReusesSource) {
  MLVertexColumnBuilder destination;
  MLVertexColumnBuilder source;
  destination.push_back_opt({1, 10});
  source.push_back_opt({2, 20});
  source.push_back_opt({1, 11});

  destination.append_from(source);
  source.push_back_opt({3, 30});
  destination.append_from(source);

  auto column = std::dynamic_pointer_cast<IVertexColumn>(destination.finish());
  ASSERT_EQ(column->size(), 4);
  EXPECT_EQ(column->get_vertex(0), (VertexRecord{1, 10}));
  EXPECT_EQ(column->get_vertex(1), (VertexRecord{2, 20}));
  EXPECT_EQ(column->get_vertex(2), (VertexRecord{1, 11}));
  EXPECT_EQ(column->get_vertex(3), (VertexRecord{3, 30}));
}

TEST(ColumnBuilderAppendTest, RemapsEdgeLabelsAndPreservesOrder) {
  const LabelTriplet first_label{1, 2, 3};
  const LabelTriplet second_label{2, 1, 4};
  BDMLEdgeColumnBuilder destination({first_label});
  BDMLEdgeColumnBuilder source({second_label, first_label});
  destination.push_back_opt(first_label, 10, 20, nullptr, Direction::kOut);
  source.push_back_opt(second_label, 30, 40, nullptr, Direction::kIn);
  source.push_back_opt(first_label, 11, 21, nullptr, Direction::kOut);

  destination.append_from(source);
  source.push_back_opt(second_label, 31, 41, nullptr, Direction::kIn);
  destination.append_from(source);

  auto column = std::dynamic_pointer_cast<IEdgeColumn>(destination.finish());
  ASSERT_EQ(column->size(), 4);
  EXPECT_EQ(column->get_edge(0).label, first_label);
  EXPECT_EQ(column->get_edge(1).label, second_label);
  EXPECT_EQ(column->get_edge(2).label, first_label);
  EXPECT_EQ(column->get_edge(3).label, second_label);
  EXPECT_EQ(column->get_edge(1).src, 30);
  EXPECT_EQ(column->get_edge(1).dst, 40);
  EXPECT_EQ(column->get_edge(1).dir, Direction::kIn);
}

}  // namespace
}  // namespace neug::execution::test
