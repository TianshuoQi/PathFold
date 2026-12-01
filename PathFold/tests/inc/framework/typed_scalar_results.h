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

#include <iomanip>
#include <limits>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <type_traits>
#include "neug/main/query_result.h"
#include "neug/utils/property/types.h"

namespace neug::test {
inline bool valid_cell(const std::string& bitmap, size_t row) {
  return bitmap.empty() ||
         (row / 8 < bitmap.size() &&
          (static_cast<unsigned char>(bitmap[row / 8]) & (1U << (row % 8))));
}

template <class Values>
std::optional<std::string> exact_scalar(const Values& values, size_t row) {
  if (!valid_cell(values.validity(), row))
    return std::nullopt;
  if (row >= static_cast<size_t>(values.values_size()))
    throw std::runtime_error("Malformed scalar result array");
  auto value = values.values(row);
  if constexpr (std::is_same_v<decltype(value), std::string>)
    return value;
  else {
    std::ostringstream text;
    if constexpr (std::is_floating_point_v<decltype(value)>)
      text << std::setprecision(
          std::numeric_limits<decltype(value)>::max_digits10);
    if constexpr (std::is_same_v<decltype(value), bool>)
      text << std::boolalpha;
    text << value;
    return text.str();
  }
}

inline std::optional<std::string> scalar_text(const Array& array, size_t row) {
  switch (array.typed_array_case()) {
#define CASE(tag, field) \
  case Array::tag:       \
    return exact_scalar(array.field(), row)
    CASE(kInt32Array, int32_array);
    CASE(kUint32Array, uint32_array);
    CASE(kInt64Array, int64_array);
    CASE(kUint64Array, uint64_array);
    CASE(kFloatArray, float_array);
    CASE(kDoubleArray, double_array);
    CASE(kStringArray, string_array);
    CASE(kBoolArray, bool_array);
    CASE(kIntervalArray, interval_array);
#undef CASE
  case Array::kDateArray:
    if (!valid_cell(array.date_array().validity(), row))
      return std::nullopt;
    return Date(array.date_array().values(row)).to_string();
  case Array::kTimestampArray:
    if (!valid_cell(array.timestamp_array().validity(), row))
      return std::nullopt;
    return DateTime(array.timestamp_array().values(row)).to_string();
  default:
    throw std::runtime_error("Audit requires scalar ID/property projections");
  }
}

inline std::vector<std::string> exact_row_values(const QueryResult& result,
                                                 size_t row) {
  std::vector<std::string> values;
  for (const auto& column : result.response().arrays()) {
    auto value = scalar_text(column, row);
    if (!value)
      throw std::runtime_error(
          "NULL mutation values require explicit typed NULL support");
    values.push_back(std::move(*value));
  }
  return values;
}

inline std::string canonical_row(const QueryResult& result, size_t row) {
  std::string key;
  for (const auto& column : result.response().arrays()) {
    auto value = scalar_text(column, row);
    key += std::to_string(column.typed_array_case()) + ":";
    if (!value)
      key += "N;";
    else
      key += "V" + std::to_string(value->size()) + ":" + *value + ";";
  }
  return key;
}
}  // namespace neug::test
