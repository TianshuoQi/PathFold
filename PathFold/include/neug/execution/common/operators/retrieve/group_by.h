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
#pragma once

#include <algorithm>
#include <atomic>
#include <exception>
#include <mutex>
#include <set>
#include <thread>
#include <type_traits>
#include <utility>

#include "neug/execution/common/context.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/utils/result.h"
#include "parallel_hashmap/phmap.h"

namespace neug {
namespace execution {

namespace group_by_detail {

struct GroupRows {
  size_t first_offset;
  std::vector<size_t> rows;
};

template <typename FUNC>
void parallel_for_ranges(size_t item_count, size_t worker_count, FUNC&& func) {
  worker_count = std::min(worker_count, std::max<size_t>(1, item_count));
  if (worker_count <= 1) {
    func(0, item_count, 0);
    return;
  }

  std::atomic<bool> failed{false};
  std::mutex error_mutex;
  std::exception_ptr first_error;
  std::vector<std::thread> workers;
  workers.reserve(worker_count);

  auto record_error = [&](std::exception_ptr error) {
    failed.store(true, std::memory_order_relaxed);
    std::lock_guard<std::mutex> lock(error_mutex);
    if (!first_error) {
      first_error = error;
    }
  };

  try {
    for (size_t worker = 0; worker < worker_count; ++worker) {
      const size_t begin = item_count * worker / worker_count;
      const size_t end = item_count * (worker + 1) / worker_count;
      workers.emplace_back([&, begin, end, worker]() {
        try {
          if (!failed.load(std::memory_order_relaxed)) {
            func(begin, end, worker);
          }
        } catch (...) {
          record_error(std::current_exception());
        }
      });
    }
  } catch (...) {
    record_error(std::current_exception());
  }

  for (auto& worker : workers) {
    worker.join();
  }
  if (first_error) {
    std::rethrow_exception(first_error);
  }
}

template <typename KEY, typename HASH = phmap::priv::hash_default_hash<KEY>,
          typename EQ = phmap::priv::hash_default_eq<KEY>, typename KEY_FUNC,
          typename KEY_RECYCLE_FUNC>
std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>>
parallel_group_rows_with_recycle(size_t row_num, size_t worker_count,
                                 KEY_FUNC&& key_func,
                                 KEY_RECYCLE_FUNC&& recycle_key) {
  using GroupMap =
      phmap::parallel_flat_hash_map_m<KEY, GroupRows, HASH, EQ,
                                      phmap::priv::Allocator<phmap::priv::Pair<
                                          const KEY, GroupRows>>,
                                      6>;
  GroupMap group_map;

  parallel_for_ranges(
      row_num, worker_count,
      [&](size_t begin, size_t end, size_t worker) {
        for (size_t i = begin; i < end; ++i) {
          KEY key = key_func(worker, i);
          group_map.lazy_emplace_l(
              key,
              [&](typename GroupMap::value_type& value) {
                value.second.first_offset =
                    std::min(value.second.first_offset, i);
                value.second.rows.push_back(i);
              },
              [&](const typename GroupMap::constructor& ctor) {
                GroupRows rows{i, {i}};
                ctor(std::move(key), std::move(rows));
              });
          recycle_key(worker, std::move(key));
        }
      });

  std::vector<GroupRows> grouped_rows;
  grouped_rows.reserve(group_map.size());
  group_map.for_each_m([&](typename GroupMap::value_type& value) {
    grouped_rows.emplace_back(std::move(value.second));
  });
  std::sort(grouped_rows.begin(), grouped_rows.end(),
            [](const GroupRows& lhs, const GroupRows& rhs) {
              return lhs.first_offset < rhs.first_offset;
            });

  std::vector<size_t> offsets;
  std::vector<std::vector<size_t>> groups;
  offsets.reserve(grouped_rows.size());
  groups.reserve(grouped_rows.size());
  for (auto& group : grouped_rows) {
    offsets.push_back(group.first_offset);
    groups.emplace_back(std::move(group.rows));
  }
  return std::make_pair(std::move(offsets), std::move(groups));
}

template <typename KEY, typename HASH = phmap::priv::hash_default_hash<KEY>,
          typename EQ = phmap::priv::hash_default_eq<KEY>, typename KEY_FUNC>
std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>>
parallel_group_rows(size_t row_num, size_t worker_count, KEY_FUNC&& key_func) {
  return parallel_group_rows_with_recycle<KEY, HASH, EQ>(
      row_num, worker_count, std::forward<KEY_FUNC>(key_func),
      [](size_t, KEY&&) {});
}

template <typename T, typename = void>
struct is_hashable : std::false_type {};

template <typename T>
struct is_hashable<
    T, std::void_t<decltype(std::declval<std::hash<T>>()(std::declval<T>()))>>
    : std::true_type {};

template <typename T, bool IS_OPTIONAL, typename EXPR>
std::vector<int64_t> count_distinct_groups(
    const std::vector<std::vector<size_t>>& groups, const EXPR& expr,
    size_t worker_count) {
  std::vector<int64_t> counts(groups.size());
  parallel_for_ranges(
      groups.size(), worker_count,
      [&](size_t begin, size_t end, size_t) {
        for (size_t group_idx = begin; group_idx < end; ++group_idx) {
          const auto& group = groups[group_idx];
          if constexpr (is_hashable<T>::value) {
            phmap::flat_hash_set<T> set;
            for (auto idx : group) {
              if constexpr (!IS_OPTIONAL) {
                set.insert(expr(idx));
              } else if (expr.has_value(idx)) {
                set.insert(expr(idx));
              }
            }
            counts[group_idx] = static_cast<int64_t>(set.size());
          } else {
            std::set<T> set;
            for (auto idx : group) {
              if constexpr (!IS_OPTIONAL) {
                set.insert(expr(idx));
              } else if (expr.has_value(idx)) {
                set.insert(expr(idx));
              }
            }
            counts[group_idx] = static_cast<int64_t>(set.size());
          }
        }
      });
  return counts;
}

}  // namespace group_by_detail

struct KeyBase {
  virtual ~KeyBase() = default;
  virtual std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>>
  group(const Context& ctx) = 0;
  virtual std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>>
  group(const Context& ctx, size_t worker_count) {
    return group(ctx);
  }
  virtual const std::vector<std::pair<int, int>>& tag_alias() const = 0;
};
template <typename EXPR>
struct Key : public KeyBase {
  Key(EXPR&& expr, const std::vector<std::pair<int, int>>& tag_alias)
      : expr(std::move(expr)), tag_alias_(tag_alias) {}
  std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>> group(
      const Context& ctx) override {
    size_t row_num = ctx.row_num();
    std::vector<std::vector<size_t>> groups;
    std::vector<size_t> offsets;
    phmap::flat_hash_map<typename EXPR::V, size_t> group_map;
    for (size_t i = 0; i < row_num; ++i) {
      auto val = expr(i);
      auto iter = group_map.find(val);
      if (iter == group_map.end()) {
        size_t idx = groups.size();
        group_map[val] = idx;
        groups.emplace_back();
        groups.back().push_back(i);
        offsets.push_back(i);
      } else {
        groups[iter->second].push_back(i);
      }
    }
    return std::make_pair(std::move(offsets), std::move(groups));
  }
  std::pair<std::vector<size_t>, std::vector<std::vector<size_t>>> group(
      const Context& ctx, size_t worker_count) override {
    if (worker_count <= 1) {
      return group(ctx);
    }
    return group_by_detail::parallel_group_rows<typename EXPR::V>(
        ctx.row_num(), worker_count,
        [&](size_t, size_t row) { return expr(row); });
  }
  const std::vector<std::pair<int, int>>& tag_alias() const override {
    return tag_alias_;
  }
  EXPR expr;
  std::vector<std::pair<int, int>> tag_alias_;
};

struct ReducerBase {
  virtual ~ReducerBase() = default;
  virtual std::shared_ptr<IContextColumn> reduce(
      const std::vector<std::vector<size_t>>& groups) = 0;
  virtual std::shared_ptr<IContextColumn> reduce(
      const std::vector<std::vector<size_t>>& groups, size_t worker_count) {
    return reduce(groups);
  }
};

struct ReduceOp {
  ReduceOp(std::unique_ptr<ReducerBase>&& reducer, int alias)
      : reducer_(std::move(reducer)), alias_(alias) {}

  void reduce(const Context& ctx, Context& ret,
              const std::vector<std::vector<size_t>>& groups,
              size_t worker_count = 1) {
    auto col = reducer_->reduce(groups, worker_count);
    ret.set(alias_, col);
  }

  std::unique_ptr<ReducerBase> reducer_;
  int alias_;
};

class GroupBy {
 public:
  static neug::result<Context> group_by(Context&& ctx,
                                        std::unique_ptr<KeyBase>&& key,
                                        std::vector<ReduceOp>&& aggrs,
                                        size_t worker_count = 1);
};

}  // namespace execution

}  // namespace neug
