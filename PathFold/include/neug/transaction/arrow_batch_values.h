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
#include <arrow/api.h>
#include <arrow/compute/api.h>
#include "neug/utils/arrow_utils.h"
#include "neug/utils/exception/exception.h"
#include "neug/utils/property/property.h"

namespace neug::detail {
inline std::vector<std::shared_ptr<arrow::Array>> cast_batch_columns(
    const std::shared_ptr<arrow::RecordBatch>& batch,
    const std::vector<DataType>& types) {
  if (batch->num_columns() != static_cast<int>(types.size()))
    THROW_INVALID_ARGUMENT_EXCEPTION(
        "Batch column count differs from its target schema");
  std::vector<std::shared_ptr<arrow::Array>> columns;
  for (size_t i = 0; i < types.size(); ++i) {
    auto target = types[i].id() == DataTypeId::kVarchar ? arrow::utf8()
                  : types[i].id() == DataTypeId::kDate
                      ? arrow::date32()
                      : PropertyTypeToArrowType(types[i]);
    auto converted = arrow::compute::Cast(
        batch->column(i), arrow::compute::CastOptions::Safe(target));
    if (!converted.ok())
      THROW_INVALID_ARGUMENT_EXCEPTION(converted.status().ToString());
    auto array = converted->make_array();
    if (array->null_count())
      THROW_INVALID_ARGUMENT_EXCEPTION(
          "NULL batch values require nullable storage");
    columns.push_back(std::move(array));
  }
  return columns;
}
inline Property batch_property(const std::shared_ptr<arrow::Array>& array,
                               int64_t row, DataTypeId type) {
  switch (type) {
#define VALUE(kind, klass, method) \
  case DataTypeId::kind:           \
    return Property::method(       \
        std::static_pointer_cast<arrow::klass>(array)->Value(row))
    VALUE(kInt32, Int32Array, from_int32);
    VALUE(kInt64, Int64Array, from_int64);
    VALUE(kUInt32, UInt32Array, from_uint32);
    VALUE(kUInt64, UInt64Array, from_uint64);
    VALUE(kFloat, FloatArray, from_float);
    VALUE(kDouble, DoubleArray, from_double);
    VALUE(kBoolean, BooleanArray, from_bool);
#undef VALUE
  case DataTypeId::kVarchar: {
    auto text =
        std::static_pointer_cast<arrow::StringArray>(array)->GetView(row);
    return Property::from_string_view({text.data(), text.size()});
  }
  case DataTypeId::kDate:
    return Property::from_date(
        Date(std::static_pointer_cast<arrow::Date32Array>(array)->Value(row)));
  case DataTypeId::kTimestampMs:
    return Property::from_datetime(DateTime(
        std::static_pointer_cast<arrow::TimestampArray>(array)->Value(row)));
  case DataTypeId::kInterval: {
    auto text =
        std::static_pointer_cast<arrow::LargeStringArray>(array)->GetView(row);
    return Property::from_interval(
        Interval(std::string_view(text.data(), text.size())));
  }
  default:
    THROW_INVALID_ARGUMENT_EXCEPTION(
        "Unsupported transactional batch property type");
  }
}
}  // namespace neug::detail
