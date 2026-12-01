/** Copyright 2020 Alibaba Group Holding Limited.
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

#include <atomic>
#include <stdexcept>

#include "neug/execution/common/operators/retrieve/group_by.h"
#include "neug/execution/common/types/graph_types.h"

namespace neug {
namespace execution {
namespace test {
namespace {

void sort_group_rows(std::vector<std::vector<size_t>>& groups) {
  for (auto& group : groups) {
    std::sort(group.begin(), group.end());
  }
}

struct ByteVectorHash {
  size_t operator()(const std::vector<char>& value) const {
    return phmap::Hash<std::string_view>()(
        std::string_view(value.data(), value.size()));
  }
};

template <typename T>
struct VectorExpr {
  const std::vector<T>& values;
  T operator()(size_t idx) const { return values[idx]; }
};

template <typename T>
struct OptionalVectorExpr {
  const std::vector<T>& values;
  const std::vector<bool>& valid;
  T operator()(size_t idx) const { return values[idx]; }
  bool has_value(size_t idx) const { return valid[idx]; }
};

}  // namespace

TEST(ParallelGroupByTest, GroupsSingleKeyAcrossWorkerBoundaries) {
  const std::vector<int64_t> keys = {7, 8, 7, 9, 8, 7, 9, 8, 7, 9, 8, 7};
  auto [offsets, groups] =
      group_by_detail::parallel_group_rows<int64_t>(
          keys.size(), 4,
          [&](size_t, size_t row) { return keys[row]; });
  sort_group_rows(groups);

  EXPECT_EQ(offsets, (std::vector<size_t>{0, 1, 3}));
  EXPECT_EQ(groups,
            (std::vector<std::vector<size_t>>{{0, 2, 5, 8, 11},
                                              {1, 4, 7, 10}, {3, 6, 9}}));
}

TEST(ParallelGroupByTest, GroupsEncodedMultiKeyDeterministically) {
  const std::vector<std::vector<char>> keys = {
      {'a', '1'}, {'b', '1'}, {'a', '1'}, {'a', '2'},
      {'b', '1'}, {'a', '2'}, {'a', '1'}, {'b', '1'}};
  const std::vector<size_t> expected_offsets = {0, 1, 3};

  for (size_t repeat = 0; repeat < 10; ++repeat) {
    auto [offsets, groups] =
        group_by_detail::parallel_group_rows<std::vector<char>,
                                             ByteVectorHash>(
            keys.size(), 4,
            [&](size_t, size_t row) { return keys[row]; });
    sort_group_rows(groups);
    EXPECT_EQ(offsets, expected_offsets);
    EXPECT_EQ(groups,
              (std::vector<std::vector<size_t>>{{0, 2, 6}, {1, 4, 7},
                                                {3, 5}}));
  }
}

TEST(ParallelGroupByTest, JoinsAllWorkersBeforeRethrowing) {
  std::atomic<int> active_workers{0};
  EXPECT_THROW(
      group_by_detail::parallel_for_ranges(
          1024, 4, [&](size_t, size_t, size_t worker) {
            struct ActiveGuard {
              explicit ActiveGuard(std::atomic<int>& active) : active(active) {
                active.fetch_add(1);
              }
              ~ActiveGuard() { active.fetch_sub(1); }
              std::atomic<int>& active;
            } guard(active_workers);
            if (worker == 1) {
              throw std::runtime_error("worker failure");
            }
            std::this_thread::yield();
          }),
      std::runtime_error);
  EXPECT_EQ(active_workers.load(), 0);
}

TEST(ParallelGroupByTest, CountDistinctMatchesSerialForIntegersAndNulls) {
  const std::vector<std::vector<size_t>> groups = {
      {0, 1, 2, 3}, {4, 5, 6}, {7, 8}};
  const std::vector<int64_t> values = {1, 1, 2, 3, 8, 8, 9, 4, 4};
  VectorExpr<int64_t> expr{values};
  EXPECT_EQ((group_by_detail::count_distinct_groups<int64_t, false>(
                groups, expr, 1)),
            (group_by_detail::count_distinct_groups<int64_t, false>(
                groups, expr, 4)));
  EXPECT_EQ((group_by_detail::count_distinct_groups<int64_t, false>(
                groups, expr, 4)),
            (std::vector<int64_t>{3, 2, 1}));

  const std::vector<bool> valid = {true, false, true, true, false,
                                   false, false, true, false};
  OptionalVectorExpr<int64_t> optional_expr{values, valid};
  EXPECT_EQ((group_by_detail::count_distinct_groups<int64_t, true>(
                groups, optional_expr, 4)),
            (std::vector<int64_t>{3, 0, 1}));
}

TEST(ParallelGroupByTest, CountDistinctSupportsVertexRecords) {
  const std::vector<std::vector<size_t>> groups = {{0, 1, 2, 3}, {4, 5}};
  const std::vector<VertexRecord> values = {
      {0, 1}, {0, 1}, {0, 2}, {1, 1}, {2, 3}, {2, 3}};
  VectorExpr<VertexRecord> expr{values};
  EXPECT_EQ((group_by_detail::count_distinct_groups<VertexRecord, false>(
                groups, expr, 4)),
            (std::vector<int64_t>{3, 1}));
}

}  // namespace test
}  // namespace execution
}  // namespace neug
