/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 * http://www.apache.org/licenses/LICENSE-2.0
 */
// Test-only process helper: creates an isolated temporary database, executes
// fixture setup, and returns read-query rows with explicit NULL validity. It
// accepts no database path and never touches an existing user database.
#include <rapidjson/document.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/prettywriter.h>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <type_traits>
#include "neug/execution/common/types/value.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"

bool valid(const std::string& bits, size_t row) {
  return bits.empty() ||
         (row / 8 < bits.size() &&
          (static_cast<unsigned char>(bits[row / 8]) & (1 << (row % 8))));
}
template <class Array>
rapidjson::Value scalar(const Array& array, size_t row,
                        rapidjson::Document::AllocatorType& alloc) {
  if (!valid(array.validity(), row))
    return rapidjson::Value();
  if (row >= static_cast<size_t>(array.values_size()))
    throw std::runtime_error("Short scalar response array");
  auto v = array.values(row);
  using T = std::decay_t<decltype(v)>;
  if constexpr (std::is_same_v<T, std::string>)
    return rapidjson::Value(v.data(), v.size(), alloc);
  else if constexpr (std::is_same_v<T, bool>)
    return rapidjson::Value(v);
  else if constexpr (std::is_floating_point_v<T>)
    return rapidjson::Value(double(v));
  else if constexpr (std::is_signed_v<T>)
    return rapidjson::Value(int64_t(v));
  else
    return rapidjson::Value(uint64_t(v));
}
rapidjson::Value cell(const neug::Array& array, size_t row,
                      rapidjson::Document::AllocatorType& alloc) {
#define READ_SCALAR(name) \
  if (array.has_##name()) \
  return scalar(array.name(), row, alloc)
  READ_SCALAR(int32_array);
  READ_SCALAR(uint32_array);
  READ_SCALAR(int64_array);
  READ_SCALAR(uint64_array);
  READ_SCALAR(float_array);
  READ_SCALAR(double_array);
  READ_SCALAR(string_array);
  READ_SCALAR(bool_array);
  READ_SCALAR(timestamp_array);
  READ_SCALAR(date_array);
  READ_SCALAR(interval_array);
  READ_SCALAR(vertex_array);
  READ_SCALAR(edge_array);
  READ_SCALAR(path_array);
#undef READ_SCALAR
  rapidjson::Value out(rapidjson::kArrayType);
  if (array.has_list_array()) {
    const auto& list = array.list_array();
    if (!valid(list.validity(), row))
      return rapidjson::Value();
    if (row + 1 >= static_cast<size_t>(list.offsets_size()))
      throw std::runtime_error("Short list offsets");
    for (auto i = list.offsets(row); i < list.offsets(row + 1); ++i)
      out.PushBack(cell(list.elements(), i, alloc), alloc);
    return out;
  }
  if (array.has_struct_array()) {
    const auto& tuple = array.struct_array();
    if (!valid(tuple.validity(), row))
      return rapidjson::Value();
    for (const auto& field : tuple.fields())
      out.PushBack(cell(field, row, alloc), alloc);
    return out;
  }
  throw std::runtime_error("Unknown response array");
}

// Preserve the wire type as well as the JSON value. Otherwise timestamps and
// integers, or single/double precision values, compare equal after decoding.
// Nested descriptors also retain the element types of lists and structs.
rapidjson::Value wireType(const neug::Array& array,
                          rapidjson::Document::AllocatorType& alloc) {
#define TYPE_SCALAR(name) \
  if (array.has_##name()) \
  return rapidjson::Value(#name, alloc)
  TYPE_SCALAR(int32_array);
  TYPE_SCALAR(uint32_array);
  TYPE_SCALAR(int64_array);
  TYPE_SCALAR(uint64_array);
  TYPE_SCALAR(float_array);
  TYPE_SCALAR(double_array);
  TYPE_SCALAR(string_array);
  TYPE_SCALAR(bool_array);
  TYPE_SCALAR(timestamp_array);
  TYPE_SCALAR(date_array);
  TYPE_SCALAR(interval_array);
  TYPE_SCALAR(vertex_array);
  TYPE_SCALAR(edge_array);
  TYPE_SCALAR(path_array);
#undef TYPE_SCALAR
  rapidjson::Value type(rapidjson::kObjectType);
  if (array.has_list_array()) {
    type.AddMember("list_array", wireType(array.list_array().elements(), alloc),
                   alloc);
    return type;
  }
  if (array.has_struct_array()) {
    rapidjson::Value fields(rapidjson::kArrayType);
    for (const auto& field : array.struct_array().fields())
      fields.PushBack(wireType(field, alloc), alloc);
    type.AddMember("struct_array", fields, alloc);
    return type;
  }
  throw std::runtime_error("Unknown response array type");
}

neug::execution::ParamsMap parameters(const rapidjson::Value& query) {
  neug::execution::ParamsMap result;
  if (!query.HasMember("parameters"))
    return result;
  for (const auto& item : query["parameters"].GetObject()) {
    std::string type;
    if (query.HasMember("parameter_types") &&
        query["parameter_types"].HasMember(item.name.GetString())) {
      const auto& declared = query["parameter_types"][item.name.GetString()];
      if (!declared.IsString())
        throw std::runtime_error("Parameter types must be strings");
      type = declared.GetString();
    }
    neug::execution::Value value(neug::DataType::UNKNOWN);
    if (type == "INTERVAL" && !item.value.IsNull()) {
      if (!item.value.IsString())
        throw std::runtime_error("INTERVAL parameters require a string");
      value = neug::execution::Value::INTERVAL(neug::Interval(std::string(item.value.GetString())));
    } else if (type == "TIMESTAMP" && !item.value.IsNull()) {
      value = neug::execution::Value::TIMESTAMPMS(
          item.value.IsString() ? neug::DateTime(std::string(item.value.GetString()))
                                : neug::DateTime(item.value.GetInt64()));
    } else if (type == "DATE" && !item.value.IsNull()) {
      if (!item.value.IsString())
        throw std::runtime_error("DATE parameters require a string");
      value = neug::execution::Value::DATE(neug::Date(std::string(item.value.GetString())));
    } else {
      value = neug::execution::Value::FromJson(item.value, neug::DataType::UNKNOWN);
    }
    result.emplace(item.name.GetString(), std::move(value));
  }
  return result;
}

int main(int argc, char** argv) {
  if (argc != 3) {
    std::cerr << "Usage: index_rewrite_fixture_runner INPUT.json OUTPUT.json\n";
    return 2;
  }
  std::string temporary;
  try {
    std::ifstream input(argv[1]);
    if (!input)
      throw std::runtime_error("Cannot open input file");
    std::ostringstream bytes;
    bytes << input.rdbuf();
    rapidjson::Document job;
    job.Parse(bytes.str().c_str());
    if (job.HasParseError() || !job.IsObject() || !job.HasMember("commands") ||
        !job["commands"].IsArray() || !job.HasMember("queries") ||
        !job["queries"].IsArray())
      throw std::runtime_error("Job requires commands and queries arrays");
    for (const auto& command : job["commands"].GetArray())
      if (!command.IsString())
        throw std::runtime_error("Fixture commands must be strings");
    for (const auto& query : job["queries"].GetArray())
      if (!query.IsObject() || !query.HasMember("id") ||
          !query["id"].IsString() || !query.HasMember("cypher") ||
          !query["cypher"].IsString() ||
          (query.HasMember("parameters") && !query["parameters"].IsObject()) ||
          (query.HasMember("parameter_types") && !query["parameter_types"].IsObject()))
        throw std::runtime_error("Read queries require string id and cypher");
    char pattern[] = "/tmp/neug-generated-fixture-XXXXXX";
    auto* directory = mkdtemp(pattern);
    if (!directory)
      throw std::runtime_error("mkdtemp failed");
    temporary = directory;
    neug::NeugDB db;
    neug::NeugDBConfig config(temporary, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_after_recovery = false;
    if (!db.Open(config))
      throw std::runtime_error("DB open failed");
    auto connection = db.Connect();
    for (const auto& command : job["commands"].GetArray()) {
      auto result = connection->Query(command.GetString());
      if (!result)
        throw std::runtime_error(result.error().ToString() + "\n" +
                                 command.GetString());
    }
    rapidjson::Document output;
    output.SetObject();
    auto& allocator = output.GetAllocator();
    output.AddMember("queries", rapidjson::Value(rapidjson::kArrayType),
                     allocator);
    for (const auto& query : job["queries"].GetArray()) {
      rapidjson::Value row(rapidjson::kObjectType);
      row.AddMember("id", rapidjson::Value(query["id"].GetString(), allocator),
                    allocator);
      auto result = connection->Query(query["cypher"].GetString(), "read", parameters(query));
      if (!result) {
        row.AddMember("ok", false, allocator);
        auto error = result.error().ToString();
        row.AddMember("error", rapidjson::Value(error.c_str(), allocator),
                      allocator);
      } else {
        const auto& response = result.value().response();
        rapidjson::Value rows(rapidjson::kArrayType),
            columns(rapidjson::kArrayType), types(rapidjson::kArrayType);
        for (const auto& name : response.schema().name())
          columns.PushBack(rapidjson::Value(name.c_str(), allocator),
                           allocator);
        for (const auto& array : response.arrays())
          types.PushBack(wireType(array, allocator), allocator);
        for (size_t i = 0; i < static_cast<size_t>(response.row_count()); ++i) {
          rapidjson::Value values(rapidjson::kArrayType);
          for (const auto& array : response.arrays())
            values.PushBack(cell(array, i, allocator), allocator);
          rows.PushBack(values, allocator);
        }
        row.AddMember("rows", rows, allocator);
        row.AddMember("columns", columns, allocator);
        row.AddMember("types", types, allocator);
        row.AddMember("ok", true, allocator);
      }
      output["queries"].PushBack(row, allocator);
    }
    connection->Close();
    db.Close();
    std::ofstream stream(argv[2]);
    rapidjson::OStreamWrapper wrapper(stream);
    rapidjson::PrettyWriter<rapidjson::OStreamWrapper> writer(wrapper);
    if (!output.Accept(writer))
      throw std::runtime_error("Cannot encode fixture response JSON");
    stream << '\n';
    stream.close();
    if (!stream)
      throw std::runtime_error("Cannot write fixture output");
    std::filesystem::remove_all(temporary);
    return 0;
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    if (!temporary.empty())
      std::filesystem::remove_all(temporary);
    return 1;
  }
}
