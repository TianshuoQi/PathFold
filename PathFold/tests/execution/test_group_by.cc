/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include <memory>
#include <utility>
#include <vector>

#include <gtest/gtest.h>

#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/operators/retrieve/group_by.h"

namespace neug::execution::test {

namespace {

class EmptyKey final : public KeyBase {
 public:
  explicit EmptyKey(std::vector<std::pair<int, int>> tagAlias)
      : tagAlias_(std::move(tagAlias)) {}

  std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>> group(
      const Context&) override {
    return {};
  }

  const std::vector<std::pair<int, int>>& tag_alias() const override {
    return tagAlias_;
  }

 private:
  std::vector<std::pair<int, int>> tagAlias_;
};

class EmptyInputCountReducer final : public ReducerBase {
 public:
  std::shared_ptr<IContextColumn> reduce(
      const std::vector<std::vector<size_t>>& groups) override {
    ValueColumnBuilder<int64_t> builder;
    if (groups.empty()) {
      builder.push_back_opt(0);
    }
    return builder.finish();
  }
};

Context makeEmptyContext() {
  ValueColumnBuilder<int64_t> builder;
  Context context;
  context.set(0, builder.finish());
  return context;
}

}  // namespace

TEST(GroupByTest, EmptyGroupedAggregateProducesNoRows) {
  auto context = makeEmptyContext();
  std::vector<ReduceOp> reducers;
  reducers.emplace_back(std::make_unique<EmptyInputCountReducer>(), 1);

  auto result = GroupBy::group_by(
      std::move(context), std::make_unique<EmptyKey>(
                              std::vector<std::pair<int, int>>{{0, 0}}),
      std::move(reducers));

  ASSERT_TRUE(result);
  EXPECT_EQ(result.value().get(0)->size(), 0);
  EXPECT_EQ(result.value().get(1)->size(), 0);
}

TEST(GroupByTest, EmptyUngroupedCountRetainsScalarZero) {
  auto context = makeEmptyContext();
  std::vector<ReduceOp> reducers;
  reducers.emplace_back(std::make_unique<EmptyInputCountReducer>(), 1);

  auto result = GroupBy::group_by(
      std::move(context),
      std::make_unique<EmptyKey>(std::vector<std::pair<int, int>>{}),
      std::move(reducers));

  ASSERT_TRUE(result);
  auto count = std::dynamic_pointer_cast<ValueColumn<int64_t>>(
      result.value().get(1));
  ASSERT_NE(count, nullptr);
  ASSERT_EQ(count->size(), 1);
  EXPECT_EQ(count->get_value(0), 0);
}

TEST(GroupByTest, OptionalEdgeIdentityStaysAlignedAfterLeadingNulls) {
  SDSLEdgeColumnBuilder builder(Direction::kOut, LabelTriplet(0, 1, 0));
  builder.push_back_null();
  builder.push_back_opt(4, 5, nullptr);  // Unknown legacy identity.
  builder.push_back_opt(1, 2, nullptr, 7, 11);
  builder.push_back_null();
  builder.push_back_opt(1, 2, nullptr, 7, 11);
  builder.push_back_opt(1, 2, nullptr, 8, 12);  // Parallel physical edge.
  auto edges = std::dynamic_pointer_cast<IEdgeColumn>(builder.finish());
  ASSERT_NE(edges, nullptr);
  ASSERT_EQ(edges->size(), 6);
  EXPECT_FALSE(edges->has_value(0));
  EXPECT_EQ(edges->get_edge(1).oe_offset, -1);
  EXPECT_EQ(edges->get_edge(2).oe_offset, 7);
  EXPECT_EQ(edges->get_edge(4), edges->get_edge(2));
  EXPECT_FALSE(edges->get_edge(4) == edges->get_edge(5));

  auto shuffled = std::dynamic_pointer_cast<IEdgeColumn>(
      edges->optional_shuffle({std::numeric_limits<size_t>::max(), 2, 4, 5, 2}));
  ASSERT_NE(shuffled, nullptr);
  EXPECT_FALSE(shuffled->has_value(0));
  EXPECT_EQ(shuffled->get_edge(1), shuffled->get_edge(2));
  EXPECT_EQ(shuffled->get_edge(1), shuffled->get_edge(4));
  EXPECT_FALSE(shuffled->get_edge(1) == shuffled->get_edge(3));
  struct Expr {
    const IEdgeColumn& column;
    EdgeRecord operator()(size_t row) const { return column.get_edge(row); }
    bool has_value(size_t row) const { return column.has_value(row); }
  } expr{*shuffled};
  for (const size_t workers : {size_t(1), size_t(4)}) {
    EXPECT_EQ((group_by_detail::count_distinct_groups<EdgeRecord, true>(
                  {{0, 1, 2, 3, 4}}, expr, workers)),
              std::vector<int64_t>({2}));
  }
}

TEST(GroupByTest, MultiSegmentEdgeIdentityIncludesLeadingAndIntermediateNulls) {
  MSEdgeColumnBuilder builder;
  const LabelTriplet first(0, 1, 0), second(0, 2, 0);
  builder.start_label_dir(first, Direction::kOut);
  builder.push_back_null();
  builder.push_back_opt(1, 2, nullptr, 3, 4);
  builder.push_back_opt(1, 2, nullptr);  // Unknown identity after known one.
  builder.start_label_dir(second, Direction::kOut);
  builder.push_back_null();
  builder.push_back_opt(1, 2, nullptr, 6, 7);
  builder.push_back_opt(1, 2, nullptr, 6, 7);
  auto edges = std::dynamic_pointer_cast<IEdgeColumn>(builder.finish());
  ASSERT_NE(edges, nullptr);
  ASSERT_EQ(edges->size(), 6);
  EXPECT_FALSE(edges->has_value(0));
  EXPECT_EQ(edges->get_edge(1).oe_offset, 3);
  EXPECT_EQ(edges->get_edge(2).oe_offset, -1);
  EXPECT_FALSE(edges->has_value(3));
  EXPECT_EQ(edges->get_edge(4).oe_offset, 6);
  EXPECT_EQ(edges->get_edge(4), edges->get_edge(5));
  EXPECT_FALSE(edges->get_edge(1) == edges->get_edge(4));
  // Shuffle across segment boundaries, retain null padding, and repeat one
  // edge. Equal endpoints on two typed domains remain different identities.
  auto shuffled = std::dynamic_pointer_cast<IEdgeColumn>(
      edges->optional_shuffle({std::numeric_limits<size_t>::max(), 4, 1, 5, 4}));
  ASSERT_NE(shuffled, nullptr);
  EXPECT_FALSE(shuffled->has_value(0));
  EXPECT_EQ(shuffled->get_edge(1), edges->get_edge(4));
  EXPECT_EQ(shuffled->get_edge(2), edges->get_edge(1));
  EXPECT_EQ(shuffled->get_edge(3), shuffled->get_edge(1));
  EXPECT_EQ(shuffled->get_edge(4), shuffled->get_edge(1));
  auto repeated = std::dynamic_pointer_cast<IEdgeColumn>(shuffled->shuffle({1, 2, 3}));
  ASSERT_NE(repeated, nullptr);
  EXPECT_EQ(repeated->get_edge(0), edges->get_edge(4));
  EXPECT_EQ(repeated->get_edge(1), edges->get_edge(1));
  EXPECT_EQ(repeated->get_edge(2), edges->get_edge(4));
}

TEST(GroupByTest, MultiSegmentShuffleRetainsParallelRelationshipIdentity) {
  MSEdgeColumnBuilder builder;
  builder.start_label_dir(LabelTriplet(0, 1, 0), Direction::kOut);
  builder.push_back_opt(1, 2, nullptr, 3, 4);
  builder.push_back_opt(1, 2, nullptr, 5, 6);
  builder.start_label_dir(LabelTriplet(0, 2, 0), Direction::kIn);
  builder.push_back_opt(1, 2, nullptr, 3, 4);
  auto edges = std::dynamic_pointer_cast<IEdgeColumn>(builder.finish());
  auto shuffled = std::dynamic_pointer_cast<IEdgeColumn>(edges->shuffle({0, 1, 2, 0}));
  ASSERT_NE(shuffled, nullptr);
  EXPECT_EQ(shuffled->get_edge(0), shuffled->get_edge(3));
  EXPECT_FALSE(shuffled->get_edge(0) == shuffled->get_edge(1));
  EXPECT_FALSE(shuffled->get_edge(0) == shuffled->get_edge(2));
  EXPECT_EQ(shuffled->get_edge(2).dir, Direction::kIn);
}

}  // namespace neug::execution::test
