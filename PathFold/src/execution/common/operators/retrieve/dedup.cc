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

#include "neug/execution/common/operators/retrieve/dedup.h"

#include <algorithm>
#include <cstdlib>
#include <string_view>
#include <glog/logging.h>
#include "neug/execution/common/columns/list_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include <tuple>

#include "neug/execution/common/columns/i_context_column.h"
#include "neug/execution/common/context.h"
#include "neug/utils/encoder.h"
#include "parallel_hashmap/phmap.h"

namespace neug {

namespace execution {

neug::result<Context> Dedup::dedup(Context&& ctx,
                                   const std::vector<size_t>& cols) {
  size_t row_num = ctx.row_num();
  std::vector<size_t> offsets;
  if (cols.size() == 0) {
    return ctx;
  }
  std::vector<size_t> effective = cols;
  const auto* disabled = std::getenv("NEUG_DISABLE_CONSTANT_LIST_DEDUP");
  if (row_num > 0 && !(disabled && std::string_view(disabled) == "1")) {
    effective.erase(std::remove_if(effective.begin(), effective.end(), [&](size_t alias) {
      auto list = std::dynamic_pointer_cast<ListColumn>(ctx.get(alias));
      if (!list || list->items().size() != row_num) { return false; }
      const auto first = list->items().front();
      return std::all_of(list->items().begin(), list->items().end(), [&](const list_item& item) {
        return item.offset == first.offset && item.length == first.length;
      });
    }), effective.end());
    if (effective.size() != cols.size()) { VLOG(1) << "Dedup skipped constant list slices"; }
  }
  if (effective.empty()) {
    if (row_num > 0) { offsets.push_back(0); }
  } else if (effective.size() == 1 &&
             ctx.get(effective[0])->column_type() != ContextColumnType::kEdge &&
             ctx.get(effective[0])->generate_dedup_offset(offsets)) {
  } else if (effective.size() == 2) {
    auto first = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(effective[0]));
    auto second = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(effective[1]));
    if (first && second && !first->is_optional() && !second->is_optional()) {
      struct PairHash {
        size_t operator()(const std::pair<uint64_t, uint64_t>& pair) const {
          auto x = pair.first ^ (pair.second + 0x9e3779b97f4a7c15ULL +
                                 (pair.first << 6) + (pair.first >> 2));
          x ^= x >> 30;
          x *= 0xbf58476d1ce4e5b9ULL;
          x ^= x >> 27;
          x *= 0x94d049bb133111ebULL;
          return static_cast<size_t>(x ^ (x >> 31));
        }
      };
      phmap::flat_hash_set<std::pair<uint64_t, uint64_t>, PairHash> seen;
      seen.reserve(row_num);
      for (size_t row = 0; row < row_num; ++row) {
        const auto left = first->get_vertex(row);
        const auto right = second->get_vertex(row);
        const auto key = std::make_pair(
            (uint64_t(left.label_) << 32) | left.vid_,
            (uint64_t(right.label_) << 32) | right.vid_);
        if (seen.emplace(key).second)
          offsets.push_back(row);
      }
    } else {
      phmap::flat_hash_set<std::string> seen;
      for (size_t row = 0; row < row_num; ++row) {
        std::vector<char> bytes;
        Encoder encoder(bytes);
        for (const auto alias : effective) {
          encode_value(ctx.get(alias)->get_elem(row), encoder);
          encoder.put_byte('#');
        }
        if (seen.emplace(bytes.begin(), bytes.end()).second)
          offsets.push_back(row);
      }
    }
  } else {
    phmap::flat_hash_set<std::string> seen;
    for (size_t row = 0; row < row_num; ++row) {
      std::vector<char> bytes;
      Encoder encoder(bytes);
      for (const auto alias : effective) {
        encode_value(ctx.get(alias)->get_elem(row), encoder);
        encoder.put_byte('#');
      }
      if (seen.emplace(bytes.begin(), bytes.end()).second)
        offsets.push_back(row);
    }
  }
  Context ret;
  for (size_t i = 0; i < cols.size(); i++) {
    ret.set(cols[i], ctx.get(cols[i]));
  }
  ret.reshuffle(offsets);
  return ret;
}

}  // namespace execution

}  // namespace neug
