/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0. */
// Executes explicit benchmark jobs. Mutations require an owned sandbox marker;
// the original database is always opened read-only by the Python driver.
#include <openssl/sha.h>
#include <rapidjson/document.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/prettywriter.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <type_traits>
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/common/serializer/buffered_reader.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_registry.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/execution_cost.h"
#include "neug/execution/common/types/value.h"
#include "neug/execution/execute/query_cache.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "statistics_collection_options.h"

namespace {
using J = rapidjson::Value;
using Alloc = rapidjson::Document::AllocatorType;
std::string encode(const J& value) {
  rapidjson::StringBuffer buffer;
  rapidjson::Writer<rapidjson::StringBuffer> writer(buffer);
  if (!value.Accept(writer))
    throw std::runtime_error(
        "Cannot encode result (nonfinite values are unsupported)");
  return buffer.GetString();
}
std::string hash(const std::string& value) {
  unsigned char bytes[SHA256_DIGEST_LENGTH];
  SHA256(reinterpret_cast<const unsigned char*>(value.data()), value.size(),
         bytes);
  std::ostringstream out;
  for (auto byte : bytes)
    out << std::hex << std::setw(2) << std::setfill('0') << unsigned(byte);
  return out.str();
}
bool valid(const std::string& bits, size_t row) {
  return bits.empty() ||
         (row / 8 < bits.size() &&
          (static_cast<unsigned char>(bits[row / 8]) & (1 << (row % 8))));
}
template <class A>
J scalar(const A& array, size_t row, Alloc& alloc) {
  if (!valid(array.validity(), row))
    return J();
  if (row >= size_t(array.values_size()))
    throw std::runtime_error("Short response array");
  auto v = array.values(row);
  using T = std::decay_t<decltype(v)>;
  if constexpr (std::is_same_v<T, std::string>)
    return J(v.data(), v.size(), alloc);
  else if constexpr (std::is_same_v<T, bool>)
    return J(v);
  else if constexpr (std::is_floating_point_v<T>) {
    if (std::isfinite(v))
      return J(double(v));
    // JSON has no IEEE nonfinite numbers. Preserve their category in an
    // unambiguous tagged cell; the separate wire schema retains FLOAT/DOUBLE.
    J tagged(rapidjson::kObjectType);
    tagged.AddMember("$nonfinite",
                     J(std::isnan(v) ? "NaN" : (std::signbit(v) ? "-Infinity" : "+Infinity"), alloc),
                     alloc);
    return tagged;
  }
  else if constexpr (std::is_signed_v<T>)
    return J(int64_t(v));
  else
    return J(uint64_t(v));
}
J cell(const neug::Array& array, size_t row, Alloc& alloc) {
#define READ(name)        \
  if (array.has_##name()) \
  return scalar(array.name(), row, alloc)
  READ(int32_array);
  READ(uint32_array);
  READ(int64_array);
  READ(uint64_array);
  READ(float_array);
  READ(double_array);
  READ(string_array);
  READ(bool_array);
  READ(timestamp_array);
  READ(date_array);
  READ(interval_array);
  READ(vertex_array);
  READ(edge_array);
  READ(path_array);
#undef READ
  J out(rapidjson::kArrayType);
  if (array.has_list_array()) {
    auto& list = array.list_array();
    if (!valid(list.validity(), row))
      return J();
    for (auto i = list.offsets(row); i < list.offsets(row + 1); ++i)
      out.PushBack(cell(list.elements(), i, alloc), alloc);
    return out;
  }
  if (array.has_struct_array()) {
    auto& tuple = array.struct_array();
    if (!valid(tuple.validity(), row))
      return J();
    for (auto& field : tuple.fields())
      out.PushBack(cell(field, row, alloc), alloc);
    return out;
  }
  throw std::runtime_error("Unsupported result type");
}
J schemaType(const neug::Array& array, Alloc& alloc) {
  J type(rapidjson::kArrayType);
  type.PushBack(int(array.typed_array_case()), alloc);
  if (array.has_list_array())
    type.PushBack(schemaType(array.list_array().elements(), alloc), alloc);
  if (array.has_struct_array())
    for (auto& field : array.struct_array().fields())
      type.PushBack(schemaType(field, alloc), alloc);
  return type;
}
void save(const rapidjson::Document& doc, const std::string& path) {
  auto temporary = path + ".tmp";
  std::ofstream stream(temporary);
  rapidjson::OStreamWrapper wrapper(stream);
  rapidjson::PrettyWriter<rapidjson::OStreamWrapper> writer(wrapper);
  if (!doc.Accept(writer))
    throw std::runtime_error("Cannot encode output");
  stream << '\n';
  stream.close();
  if (!stream)
    throw std::runtime_error("Cannot save output");
  std::filesystem::rename(temporary, path);
}
neug::execution::ParamsMap parameters(const rapidjson::Value& query) {
  neug::execution::ParamsMap result;
  if (!query.HasMember("parameters"))
    return result;
  if (!query["parameters"].IsObject() ||
      (query.HasMember("parameter_types") && !query["parameter_types"].IsObject()))
    throw std::runtime_error("parameters and parameter_types must be objects");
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
      if (!item.value.IsString() && !item.value.IsInt64())
        throw std::runtime_error("TIMESTAMP requires an ISO string or integer milliseconds");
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

using Clock = std::chrono::steady_clock;

struct CompiledRead {
  std::string_view query;
  neug::main::ClientContext* context = nullptr;
  std::unique_ptr<neug::planner::LogicalPlan> plan;
  bool compared = false, complete = false;
  uint64_t alternatives = 0, failures = 0, selectedWork = 0, originalWork = 0;
  double prepareMs = 0, snapshotMs = 0;
};

void savePreparedRead(CompiledRead& read, neug::main::ClientContext& context,
                      neug::main::PreparedStatement& prepared) {
  if (!prepared.isSuccess())
    throw std::runtime_error("Prepare failed: " + prepared.getErrorMessage());
  if (!prepared.isReadOnly() || !prepared.getParameterMap().empty() ||
      !prepared.logicalPlan)
    throw std::runtime_error("Expected a prepared parameter-free read plan");
  read.plan = prepared.logicalPlan->shallowCopy();
  read.context = &context;
  read.compared = prepared.indexRewriteCostCompared;
  read.complete = prepared.indexRewriteSearchComplete;
  read.alternatives = prepared.indexRewriteAlternatives;
  read.failures = prepared.indexRewriteSearchFailures;
  read.selectedWork = prepared.indexRewriteSelectedWork;
  read.originalWork = prepared.indexRewriteOriginalWork;
}

class ScopedReadCapture {
 public:
  explicit ScopedReadCapture(CompiledRead* read)
      : observer([read](neug::main::ClientContext& context, std::string_view query,
                        neug::main::PreparedStatement& prepared, double prepareMs) {
          if (query != read->query || read->plan || !prepared.isSuccess()) return;
          const auto started = Clock::now();
          read->prepareMs = prepareMs;
          savePreparedRead(*read, context, prepared);
          read->snapshotMs = std::chrono::duration<double, std::milli>(
              Clock::now() - started).count();
        }),
        previous(neug::main::ClientContext::exchangePrepareObserver(read ? &observer : nullptr)) {}

  ~ScopedReadCapture() {
    neug::main::ClientContext::exchangePrepareObserver(previous);
  }

 private:
  neug::main::ClientContext::PrepareObserver observer;
  const neug::main::ClientContext::PrepareObserver* previous;
};

void writePlanEvidence(const CompiledRead& read, const std::filesystem::path& database,
                       J& row, Alloc& alloc) {
  if (!read.context || !read.plan)
    throw std::runtime_error("No plan captured from query preparation");
  auto& context = *read.context;
  auto* catalog = context.getCatalog();
  const auto& directory = catalog->getCatalogDirectory();
  if (directory.empty() || !std::filesystem::equivalent(directory, database))
    throw std::runtime_error("Plan capture must use the opened database catalog");
  const auto plan = read.plan->toString();
  row.AddMember("logical_plan", J(plan.c_str(), alloc), alloc);
  rapidjson::Document score;
  score.Parse(neug::planner::executionCostJson(
      neug::planner::estimateExecutionCost(*read.plan, &context)).c_str());
  row.AddMember("execution_cost", J(score, alloc), alloc);
  J search(rapidjson::kObjectType);
  search.AddMember("scope", "v4_match_prefixes_and_legacy_route", alloc);
  search.AddMember("compared", read.compared, alloc);
  search.AddMember("complete", read.complete, alloc);
  search.AddMember("alternatives", read.alternatives, alloc);
  search.AddMember("failures", read.failures, alloc);
  search.AddMember("selected_work", read.selectedWork, alloc);
  search.AddMember("original_work", read.originalWork, alloc);
  row.AddMember("index_rewrite_search", std::move(search), alloc);
  row.AddMember("logical_plan_stage", "execution_preparation", alloc);
  row.AddMember("plan_source", "opened_database_catalog", alloc);
  row.AddMember("catalog_directory", J(directory.c_str(), alloc), alloc);
  for (const auto* key : {"NEUG_DISABLE_INDEX_REWRITE", "NEUG_INDEX_REWRITE_ALLOW_TARGETS",
                          "NEUG_INDEX_REWRITE_SEARCH_MODE"}) {
    const auto* value = std::getenv(key);
    row.AddMember(J(key, alloc), value ? J(value, alloc) : J(), alloc);
  }
  J indexes(rapidjson::kArrayType);
  auto entries = catalog->getExtendedIndexEntries(context.getTransaction());
  std::sort(entries.begin(), entries.end(), [](const auto* left, const auto* right) {
    return left->getName() < right->getName();
  });
  for (const auto* entry : entries) {
    if (entry->getIndexType() != "FILL" ||
        catalog->isExtendedIndexBuilding(entry->getName())) continue;
    std::unique_ptr<neug::catalog::FillIndexAuxInfo> restored;
    const neug::catalog::FillIndexAuxInfo* info;
    if (entry->isLoaded()) {
      info = &entry->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
    } else {
      restored.reset(neug::catalog::FillIndexAuxInfo::deserialize(entry->getAuxBufferReader()));
      info = restored.get();
    }
    J index(rapidjson::kObjectType), columns(rapidjson::kArrayType);
    index.AddMember("name", J(entry->getName().c_str(), alloc), alloc);
    index.AddMember("table", J(info->getTableName().c_str(), alloc), alloc);
    index.AddMember("table_id", uint64_t(entry->getTableID()), alloc);
    index.AddMember("state", "READY", alloc);
    for (const auto& column : info->getTargetColumns())
      columns.PushBack(J(column.c_str(), alloc), alloc);
    index.AddMember("target_columns", std::move(columns), alloc);
    indexes.PushBack(std::move(index), alloc);
  }
  row.AddMember("ready_fill_indexes", std::move(indexes), alloc);
}

void captureLogicalPlan(const J& query, const std::filesystem::path& database,
                        J& row, Alloc& alloc) {
  neug::main::ClientContext context(neug::main::MetadataRegistry::getMetadata());
  auto parsed = neug::parser::Parser::parseQuery(query["cypher"].GetString());
  if (parsed.size() != 1 || parsed[0]->getStatementType() !=
                                neug::common::StatementType::QUERY)
    throw std::runtime_error("Plan capture supports one original read query only");
  const auto started = Clock::now();
  auto prepared = context.prepare(query["cypher"].GetString());
  row.AddMember("diagnostic_prepare_ms",
      std::chrono::duration<double, std::milli>(Clock::now() - started).count(), alloc);
  CompiledRead read;
  savePreparedRead(read, context, *prepared);
  writePlanEvidence(read, database, row, alloc);
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 3)
    return 2;
  try {
    std::ifstream input(argv[1]);
    std::ostringstream bytes;
    bytes << input.rdbuf();
    rapidjson::Document job;
    job.Parse(bytes.str().c_str());
    if (job.HasParseError() || !job.IsObject())
      throw std::runtime_error("Invalid job");
    const auto collectionLimits = neug::tools::statisticsCollectionLimits(job);
    if (job.HasMember("prepare_only") && !job["prepare_only"].IsBool())
      throw std::runtime_error("prepare_only must be a boolean");
    const bool prepareOnly = job.HasMember("prepare_only") && job["prepare_only"].GetBool();
    if (job.HasMember("capture_execution_plans") && !job["capture_execution_plans"].IsBool())
      throw std::runtime_error("capture_execution_plans must be a boolean");
    const bool captureExecution = job.HasMember("capture_execution_plans") &&
                                  job["capture_execution_plans"].GetBool();
    // This runner is a standalone process; set capture before opening its DB.
    if (setenv("NEUG_CAPTURE_EXECUTION_PLAN", captureExecution ? "1" : "0", 1) != 0)
      throw std::runtime_error("Cannot configure execution plan capture");
    std::filesystem::path database(job["database"].GetString());
    bool write = job.HasMember("commands") && !job["commands"].Empty();
    for (const auto& query : job["queries"].GetArray()) {
      if (query.HasMember("observe_execution_plan") &&
          !query["observe_execution_plan"].IsBool())
        throw std::runtime_error("observe_execution_plan must be a boolean");
      if (prepareOnly || query.HasMember("capture_logical_plan")) {
        if (query.HasMember("capture_logical_plan") && !query["capture_logical_plan"].IsBool())
          throw std::runtime_error("capture_logical_plan must be a boolean");
        if (prepareOnly || query["capture_logical_plan"].GetBool()) {
          for (const auto* field : {"parameters", "parameter_types"})
            if (query.HasMember(field) &&
                (!query[field].IsObject() || query[field].MemberCount() != 0))
              throw std::runtime_error("Plan capture currently supports parameter-free queries only");
          if (query.HasMember("online_commands") &&
              (!query["online_commands"].IsArray() || !query["online_commands"].Empty()))
            throw std::runtime_error("Plan capture does not support mutable online commands");
        }
      }
      if (!query.HasMember("online_commands"))
        continue;
      if (!query["online_commands"].IsArray())
        throw std::runtime_error("online_commands must be an array");
      for (const auto& command : query["online_commands"].GetArray())
        if (!command.IsString())
          throw std::runtime_error("Online commands must be Cypher strings");
      write |= !query["online_commands"].Empty();
    }
    if (prepareOnly && write)
      throw std::runtime_error("prepare_only forbids setup and online commands");
    if (write && !std::filesystem::exists(database / ".index-runtime-sandbox"))
      throw std::runtime_error("Mutations require an owned runtime sandbox");
    int warmup = job.HasMember("warmup") ? job["warmup"].GetInt() : 1;
    int runs = job.HasMember("runs") ? job["runs"].GetInt() : 5;
    if (warmup < 0 || runs < 1)
      throw std::runtime_error("Invalid repetitions");
    size_t maxRows =
        job.HasMember("max_rows") ? job["max_rows"].GetUint64() : 1000000;
    neug::NeugDB db;
    neug::NeugDBConfig config(database.string(), 1);
    if (collectionLimits) config.degree_statistics_limits = *collectionLimits;
    config.mode = write ? neug::DBMode::READ_WRITE : neug::DBMode::READ_ONLY;
    config.checkpoint_on_close = write;
    config.compact_on_close = config.enable_auto_compaction =
        config.checkpoint_after_recovery = false;
    if (!db.Open(config))
      throw std::runtime_error("Cannot open database");
    auto connection = db.Connect();
    if (job.HasMember("commands"))
      for (auto& command : job["commands"].GetArray()) {
        auto result = connection->Query(command.GetString());
        if (!result)
          throw std::runtime_error(result.error().ToString());
      }
    rapidjson::Document output;
    output.SetObject();
    auto& alloc = output.GetAllocator();
    output.AddMember("complete", false, alloc);
    // Storage label IDs and their frontier share label_t. Keep this real
    // allocation frontier (including tombstones) separate from live YAML
    // types, so a selected hypothetical catalog can respect physical slots.
    J capacity(rapidjson::kObjectType);
    capacity.AddMember("edge_label_frontier", uint64_t(db.schema().edge_label_frontier()), alloc);
    capacity.AddMember("active_edge_labels", uint64_t(db.schema().edge_label_num()), alloc);
    capacity.AddMember("vertex_label_frontier", uint64_t(db.schema().vertex_label_frontier()), alloc);
    capacity.AddMember("maximum_edge_label_frontier", uint64_t(std::numeric_limits<neug::label_t>::max()), alloc);
    capacity.AddMember("label_bits", uint64_t(sizeof(neug::label_t) * 8), alloc);
    capacity.AddMember("source", "opened_database_schema", alloc);
    output.AddMember("native_label_capacity", std::move(capacity), alloc);
    if (collectionLimits)
      output.AddMember("statistics_collection_limits",
          neug::tools::statisticsCollectionLimitsJson(config.degree_statistics_limits, alloc), alloc);
    output.AddMember("prepare_only", prepareOnly, alloc);
    output.AddMember("executes_queries", !prepareOnly, alloc);
    output.AddMember("result_encoding", "typed_json_with_tagged_ieee_nonfinite_v1", alloc);
    output.AddMember("queries", J(rapidjson::kArrayType), alloc);
    save(output, argv[2]);
    for (auto& query : job["queries"].GetArray()) {
      J row(rapidjson::kObjectType), samples(rapidjson::kArrayType);
      row.AddMember("id", J(query["id"].GetString(), alloc), alloc);
      const auto onlineStages = query.HasMember("online_commands")
                                    ? query["online_commands"].Size()
                                    : 0u;
      if (onlineStages) {
        row.AddMember("online_commands_sha256",
                      J(hash(encode(query["online_commands"])).c_str(), alloc),
                      alloc);
        row.AddMember("cost_scope", "sequential_complete_request", alloc);
      }
      const auto params = parameters(query);
      const bool capturePlan = query.HasMember("capture_logical_plan") &&
                               query["capture_logical_plan"].GetBool();
      const bool observeExecution =
          query.HasMember("selector_cypher") ||
          (query.HasMember("observe_execution_plan") &&
           query["observe_execution_plan"].IsBool() &&
           query["observe_execution_plan"].GetBool());
      const bool captureFromExecution = capturePlan && observeExecution &&
                                        !prepareOnly && warmup > 0 && !write;
      if (prepareOnly || (capturePlan && !captureFromExecution)) {
        try {
          captureLogicalPlan(query, database, row, alloc);
          row.AddMember("plan_capture_ok", true, alloc);
        } catch (const std::exception& error) {
          row.AddMember("plan_capture_ok", false, alloc);
          row.AddMember("plan_capture_error", J(error.what(), alloc), alloc);
        }
      }
      if (prepareOnly) {
        row.AddMember("ok", row["plan_capture_ok"].GetBool(), alloc);
        row.AddMember("samples", std::move(samples), alloc);
        output["queries"].PushBack(std::move(row), alloc);
        save(output, argv[2]);
        continue;
      }
      bool ok = true;
      CompiledRead selectorRead;
      const bool hasSelector = query.HasMember("selector_cypher");
      if (hasSelector) {
        if (!captureFromExecution || !query["selector_cypher"].IsString() || !params.empty())
          throw std::runtime_error("Selector cache priming requires a parameter-free read job");
        selectorRead.query = query["selector_cypher"].GetString();
        ScopedReadCapture capture(&selectorRead);
        auto cached = db.GetQueryCache()->PrimeReadRewrite(
            db.schema(), query["cypher"].GetString(), query["selector_cypher"].GetString());
        if (!cached || !selectorRead.plan) {
          const auto message = cached ? std::string("Missing cache compilation evidence")
                                      : cached.error().ToString();
          row.AddMember("cache_prime_error", J(message.c_str(), alloc), alloc);
          ok = false;
        }
      }
      for (int repetition = -warmup; ok && repetition < runs; ++repetition) {
        const bool captureFirst = captureFromExecution && repetition == -warmup;
        CompiledRead read;
        read.query = query["cypher"].GetString();
        ScopedReadCapture capture(captureFirst ? &read : nullptr);
        std::vector<std::shared_ptr<const std::string>> executedPlans;
        if (captureExecution) executedPlans.reserve(onlineStages + 1);
        auto start = Clock::now();
        // Producer writes and consumer reads form one timed request. Schema
        // preparation and offline FILL stay in the untimed job.commands.
        if (onlineStages)
          for (const auto& command : query["online_commands"].GetArray()) {
            auto result = connection->Query(command.GetString());
            if (!result) {
              row.AddMember("error",
                            J(("Online stage failed: " +
                               result.error().ToString()).c_str(), alloc),
                            alloc);
              ok = false;
              break;
            }
            if (captureExecution) executedPlans.push_back(result->execution_plan());
          }
        if (!ok)
          break;
        auto result = connection->Query(query["cypher"].GetString(), "read", params);
        auto elapsed = std::chrono::duration<double, std::milli>(Clock::now() - start).count();
        if (captureFirst && result) {
          try {
            if (hasSelector && read.plan)
              throw std::runtime_error("The original query missed its injected cache entry");
            if (hasSelector) {
              writePlanEvidence(selectorRead, database, row, alloc);
              row.AddMember("plan_capture_mode", "selector_cache_hit", alloc);
              row.AddMember("selector_cache_compile_ms", selectorRead.prepareMs, alloc);
              row.AddMember("execution_prepare_ms", 0, alloc);
              row.AddMember("execution_plan_snapshot_ms", selectorRead.snapshotMs, alloc);
            } else {
              writePlanEvidence(read, database, row, alloc);
              row.AddMember("plan_capture_mode", "first_execution_prepare", alloc);
              row.AddMember("execution_prepare_ms", read.prepareMs, alloc);
              row.AddMember("execution_plan_snapshot_ms", read.snapshotMs, alloc);
            }
            row.AddMember("plan_capture_ok", true, alloc);
          } catch (const std::exception& error) {
            row.AddMember("plan_capture_ok", false, alloc);
            row.AddMember("plan_capture_error", J(error.what(), alloc), alloc);
          }
        }
        if (!result) {
          row.AddMember("error", J(result.error().ToString().c_str(), alloc),
                        alloc);
          ok = false;
          break;
        }
        auto& response = result->response();
        if (captureExecution) executedPlans.push_back(result->execution_plan());
        if (size_t(response.row_count()) > maxRows) {
          row.AddMember("error", "Result exceeds explicit row cap", alloc);
          ok = false;
          break;
        }
        J columns(rapidjson::kArrayType), types(rapidjson::kArrayType),
            schema(rapidjson::kArrayType), rows(rapidjson::kArrayType);
        for (auto& name : response.schema().name())
          columns.PushBack(J(name.c_str(), alloc), alloc);
        for (auto& array : response.arrays()) {
          types.PushBack(int(array.typed_array_case()), alloc);
          schema.PushBack(schemaType(array, alloc), alloc);
        }
        std::vector<std::string> canonical;
        const bool exportRows = repetition == runs - 1 &&
                                query.HasMember("export_rows") &&
                                query["export_rows"].GetBool();
        // The output document lives for the entire job. Its pool must not own
        // temporary rows from signature-only queries or earlier repetitions.
        // Reuse a small scratch buffer for one row, and copy only requested
        // final output into the long-lived pool before resetting that buffer.
        alignas(std::max_align_t) std::array<char, 4096> scratchBuffer;
        Alloc scratch(scratchBuffer.data(), scratchBuffer.size());
        for (int i = 0; i < response.row_count(); ++i) {
          {
            J values(rapidjson::kArrayType);
            for (auto& array : response.arrays())
              values.PushBack(cell(array, i, scratch), scratch);
            canonical.push_back(encode(values));
            if (exportRows)
              rows.PushBack(J(values, alloc), alloc);
          }
          scratch.Clear();
        }
        // Preserve order when the caller requires it, otherwise compare bags.
        if (!query.HasMember("ordered") || !query["ordered"].GetBool())
          std::sort(canonical.begin(), canonical.end());
        std::string payload;
        for (auto& value : canonical)
          payload += std::to_string(value.size()) + ":" + value;
        J sample(rapidjson::kObjectType);
        sample.AddMember("phase", J(repetition < 0 ? "warmup" : "timed", alloc),
                         alloc);
        sample.AddMember("ok", true, alloc);
        sample.AddMember("elapsed_ms", elapsed, alloc);
        if (captureExecution) {
          J plans(rapidjson::kArrayType);
          for (const auto& plan : executedPlans) {
            if (!plan) throw std::runtime_error("Missing executed cache-entry plan evidence");
            J evidence(rapidjson::kObjectType);
            evidence.AddMember("physical_plan", J(plan->c_str(), alloc), alloc);
            evidence.AddMember("sha256", J(hash(*plan).c_str(), alloc), alloc);
            plans.PushBack(std::move(evidence), alloc);
          }
          sample.AddMember("execution_plans", std::move(plans), alloc);
          sample.AddMember("execution_plan_source", "executed_cache_entry", alloc);
        }
        sample.AddMember("row_count", response.row_count(), alloc);
        auto resultHash = hash(payload),
             schemaHash = hash(encode(columns) + encode(schema));
        sample.AddMember("result_sha256", J(resultHash.c_str(), alloc), alloc);
        sample.AddMember("schema_sha256", J(schemaHash.c_str(), alloc), alloc);
        samples.PushBack(std::move(sample), alloc);
        if (repetition == runs - 1) {
          row.AddMember("columns", std::move(columns), alloc);
          row.AddMember("types", std::move(types), alloc);
          if (exportRows)
            row.AddMember("rows", std::move(rows), alloc);
        }
      }
      row.AddMember("ok", ok, alloc);
      row.AddMember("samples", std::move(samples), alloc);
      output["queries"].PushBack(std::move(row), alloc);
      save(output, argv[2]);
    }
    connection->Close();
    db.Close();
    output["complete"].SetBool(true);
    save(output, argv[2]);
    return 0;
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
