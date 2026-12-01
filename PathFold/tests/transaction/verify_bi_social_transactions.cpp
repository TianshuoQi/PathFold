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
// Verify all BI materializations together against independent source queries.
// The caller supplies a disposable database copy. This executable opens it
// once.
#include <glog/logging.h>
#include <rapidjson/document.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>

#include <dlfcn.h>
#include <sys/resource.h>
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <optional>
#include <regex>
#include <set>
#include <sstream>
#include <stdexcept>
#include <unordered_map>
#include <vector>

#include "bi_source_state.h"
#include "neug/execution/common/columns/i_context_column.h"
#include "neug/execution/common/operators/retrieve/sink.h"
#include "neug/execution/execute/query_cache.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/transaction/read_transaction.h"
#include "neug/transaction/fill_maintenance_profiler.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/local_wal_parser.h"
#include "neug/transaction/wal/local_wal_writer.h"

namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
using Json = rapidjson::Value;

void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
}
std::string str(const Json& object, const char* name) {
  return object[name].GetString();
}
std::string text(const Json& value) {
  rapidjson::StringBuffer buffer;
  rapidjson::Writer<rapidjson::StringBuffer> writer(buffer);
  value.Accept(writer);
  return buffer.GetString();
}
rapidjson::Document parse(const std::string& value) {
  rapidjson::Document result;
  result.Parse(value.c_str());
  require(!result.HasParseError(), "Invalid JSON");
  return result;
}
std::string load(const fs::path& path) {
  std::ifstream file(path);
  require(file.good(), "Cannot read " + path.string());
  return {std::istreambuf_iterator<char>(file), {}};
}
uint64_t elapsed(Clock::time_point start) {
  return std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() -
                                                               start)
      .count();
}
std::string upper(std::string value) {
  std::transform(value.begin(), value.end(), value.begin(), ::toupper);
  return value;
}

class Reports {
 public:
  explicit Reports(const fs::path& path) : out_(path / "events.jsonl") {
    require(out_.good(), "Cannot create report");
  }
  void emit(const std::string& event,
            const std::map<std::string, std::string>& strings = {},
            const std::map<std::string, uint64_t>& numbers = {},
            const std::vector<std::string>& differences = {}) {
    rapidjson::StringBuffer buffer;
    rapidjson::Writer<rapidjson::StringBuffer> writer(buffer);
    writer.StartObject();
    writer.Key("event");
    writer.String(event.c_str());
    for (const auto& [k, v] : strings) {
      writer.Key(k.c_str());
      writer.String(v.c_str());
    }
    for (const auto& [k, v] : numbers) {
      writer.Key(k.c_str());
      writer.Uint64(v);
    }
    if (!differences.empty()) {
      writer.Key("differences");
      writer.StartArray();
      for (const auto& value : differences)
        writer.String(value.c_str());
      writer.EndArray();
    }
    writer.EndObject();
    out_ << buffer.GetString() << std::endl;
    std::cout << buffer.GetString() << std::endl;
  }

 private:
  std::ofstream out_;
};

struct Cell {
  enum Kind { Null, Number, String } kind = Null;
  long double number = 0;
  std::string string;
  static Cell numeric(long double x) { return {Number, x, {}}; }
  static Cell stringValue(std::string x) { return {String, 0, std::move(x)}; }
  std::string repr() const {
    if (kind == Null)
      return "null";
    if (kind == String)
      return "\"" + string + "\"";
    std::ostringstream out;
    out << std::setprecision(18) << number;
    return out.str();
  }
  bool operator==(const Cell& other) const {
    if (kind != other.kind)
      return false;
    if (kind == Number) {
      // Integer counts and the large no-match weight sentinel must never
      // conceal a whole-row delta behind a relative floating tolerance.
      if (std::floor(number) == number &&
          std::floor(other.number) == other.number)
        return number == other.number;
      return std::abs(number - other.number) <= 1e-10L;
    }
    return string == other.string;
  }
};
bool valid(const std::string& bits, size_t row) {
  return bits.empty() ||
         (row / 8 < bits.size() &&
          (static_cast<unsigned char>(bits[row / 8]) & (1 << (row % 8))));
}
Cell cell(const neug::Array& array, size_t row) {
#define NUMBER_CASE(Kind, accessor)                          \
  case neug::Array::Kind:                                    \
    return valid(array.accessor().validity(), row)           \
               ? Cell::numeric(array.accessor().values(row)) \
               : Cell{};
  switch (array.typed_array_case()) {
    NUMBER_CASE(kInt32Array, int32_array)
    NUMBER_CASE(kInt64Array, int64_array)
    NUMBER_CASE(kUint32Array, uint32_array)
    NUMBER_CASE(kUint64Array, uint64_array)
    NUMBER_CASE(kDoubleArray, double_array)
    NUMBER_CASE(kFloatArray, float_array)
    NUMBER_CASE(kBoolArray, bool_array)
  case neug::Array::kStringArray:
    return valid(array.string_array().validity(), row)
               ? Cell::stringValue(array.string_array().values(row))
               : Cell{};
  default:
    throw std::runtime_error("Unsupported reference result type");
  }
#undef NUMBER_CASE
}
Cell cell(const neug::Property& property) {
  switch (property.type()) {
  case neug::DataTypeId::kEmpty:
    return {};
  case neug::DataTypeId::kVarchar:
    return Cell::stringValue(std::string(property.as_string_view()));
  case neug::DataTypeId::kInt64:
    return Cell::numeric(property.as_int64());
  case neug::DataTypeId::kInt32:
    return Cell::numeric(property.as_int32());
  case neug::DataTypeId::kDouble:
    return Cell::numeric(property.as_double());
  case neug::DataTypeId::kFloat:
    return Cell::numeric(property.as_float());
  default:
    throw std::runtime_error("Unsupported materialized property type " +
                             property.to_string());
  }
}
Cell cell(const neug::execution::Value& value) {
  if (value.IsNull())
    return {};
  switch (value.type().id()) {
  case neug::DataTypeId::kVarchar:
    return Cell::stringValue(neug::execution::StringValue::Get(value));
  case neug::DataTypeId::kInt64:
    return Cell::numeric(value.GetValue<int64_t>());
  case neug::DataTypeId::kInt32:
    return Cell::numeric(value.GetValue<int32_t>());
  case neug::DataTypeId::kUInt64:
    return Cell::numeric(value.GetValue<uint64_t>());
  case neug::DataTypeId::kUInt32:
    return Cell::numeric(value.GetValue<uint32_t>());
  case neug::DataTypeId::kDouble:
    return Cell::numeric(value.GetValue<double>());
  case neug::DataTypeId::kFloat:
    return Cell::numeric(value.GetValue<float>());
  case neug::DataTypeId::kBoolean:
    return Cell::numeric(value.GetValue<bool>());
  default:
    throw std::runtime_error("Unsupported oracle scalar type " +
                             value.to_string());
  }
}

struct OracleKey {
  int64_t source = 0, destination = 0;
  uint32_t sourceLabel = 0, destinationLabel = 0;
  bool operator==(const OracleKey&) const = default;
};
struct OracleKeyHash {
  size_t operator()(const OracleKey& key) const {
    size_t hash = std::hash<int64_t>{}(key.source);
    auto mix = [&](uint64_t value) {
      hash ^= std::hash<uint64_t>{}(value) + 0x9e3779b97f4a7c15ULL +
              (hash << 6) + (hash >> 2);
    };
    mix(key.destination);
    mix(key.sourceLabel);
    mix(key.destinationLabel);
    return hash;
  }
};

uint64_t residentKiB() {
  std::ifstream status("/proc/self/status");
  std::string line;
  while (std::getline(status, line))
    if (line.starts_with("VmRSS:")) {
      std::istringstream value(line.substr(6));
      uint64_t result = 0;
      value >> result;
      return result;
    }
  return 0;
}
uint64_t peakResidentKiB() {
  rusage usage{};
  return getrusage(RUSAGE_SELF, &usage) == 0 ? usage.ru_maxrss : 0;
}
void releaseOraclePages() {
  // The executable already loads mimalloc through libneug. No new link-time
  // dependency is needed; the normal allocator remains valid if unavailable.
  using Collect = void (*)(bool);
  static auto collect =
      reinterpret_cast<Collect>(dlsym(RTLD_DEFAULT, "mi_collect"));
  if (collect)
    collect(true);
}

std::string anchoredOracle(const Json& target, const std::string& label,
                           bool batch = false) {
  auto oracle = str(target, "oracle");
  const auto variable = str(target, "anchor");
  // Only this known projection is flattened: it has no DISTINCT, aggregate or
  // filter, and KNOWS cannot alias any relationship in the following pattern.
  if (str(target, "target").starts_with("KNOWS(bi14_")) {
    const std::regex projection(R"(\bWITH\s+pA\s*,\s*pB\s+MATCH\b)",
                                std::regex::icase);
    require(std::regex_search(oracle, projection),
            "Unexpected BI14 source projection");
    oracle = std::regex_replace(oracle, projection, ",");
  }
  // Keep labels separate even when COMMENT and POST have the same external ID.
  const std::regex anchorNode(
      "\\(\\s*" + variable +
      "(?=\\s*[:)])(?:\\s*:\\s*[A-Za-z_][A-Za-z_0-9]*)*");
  require(std::regex_search(oracle, anchorNode), "Cannot locate oracle anchor");
  // The first occurrence is the MATCH node. Replacing later occurrences would
  // also rewrite scalar function arguments such as label(message).
  oracle = std::regex_replace(oracle, anchorNode, "(" + variable + ":" + label,
                              std::regex_constants::format_first_only);
  std::smatch boundary;
  require(
      std::regex_search(oracle, boundary,
                        std::regex(R"(\b(WITH|RETURN)\b)", std::regex::icase)),
      "Cannot locate oracle aggregation boundary");
  const auto end = static_cast<size_t>(boundary.position());
  const auto match = oracle.substr(0, end);
  std::smatch where;
  require(!batch || (str(target, "target") == "BI4_MESSAGE_COUNT()" &&
                      label == "FORUM"),
          "Only the BI4 forum oracle accepts a batch of anchors");
  const auto predicate = variable +
                         (batch ? ".id IN CAST($validation_anchors, 'INT64[]')"
                                : ".id = $validation_anchor");
  if (std::regex_search(match, where,
                        std::regex(R"(\bWHERE\b)", std::regex::icase))) {
    const auto start = static_cast<size_t>(where.position());
    const auto body = start + where.length();
    return match.substr(0, start) + "WHERE (" + match.substr(body) + ") AND " +
           predicate + " " + oracle.substr(end);
  }
  return match + " WHERE " + predicate + " " + oracle.substr(end);
}
using Values = std::vector<Cell>;
using Focus = std::map<std::string, std::set<int64_t>>;
using Snapshot = std::map<std::string, std::multiset<std::string>>;
bool requiredTarget(const Json& target) {
  return !target.HasMember("required") || target["required"].GetBool();
}
int validationMemoryLevel(const Json& config) {
  if (!config.HasMember("memory_level"))
    return 1;
  require(config["memory_level"].IsInt() &&
              config["memory_level"].GetInt() >= 0 &&
              config["memory_level"].GetInt() <= 2,
          "memory_level must be 0 (file-backed), 1 (memory), or 2 (hugepages)");
  return config["memory_level"].GetInt();
}
struct InjectedAbort : std::runtime_error {
  InjectedAbort() : std::runtime_error("Verifier injected exception") {}
};
size_t changedRows(const Snapshot& before, const Snapshot& after,
                   std::vector<std::string>* details = nullptr) {
  size_t count = 0;
  auto note = [&](const std::string& key) {
    ++count;
    if (details && details->size() < 20)
      details->push_back(key);
  };
  for (const auto& [key, values] : before) {
    auto found = after.find(key);
    if (found == after.end() || found->second != values)
      note(key);
  }
  for (const auto& [key, values] : after)
    if (!before.contains(key))
      note(key);
  return count;
}
std::string repr(const Values& values) {
  std::string result = "[";
  for (const auto& value : values)
    result += value.repr() + ",";
  return result + "]";
}

class Engine {
 public:
  struct TransactionTiming {
    uint64_t total_ns = 0;
    uint64_t commit_ns = 0;
    uint64_t maintenance_ns = 0;
    uint64_t pure_transaction_ns = 0;
    uint64_t maintenance_callbacks = 0;
    uint64_t outermost_callbacks = 0;
    uint64_t inclusive_edge_callback_ns = 0;
  };

  Engine(const fs::path& path, Reports& reports, int memoryLevel = 1)
      : logger_((path / "wal").string(), 0),
        allocator_(neug::MemoryStrategy::kMemoryOnly, ""),
        reports_(reports) {
    neug::NeugDBConfig config(path.string(), 8);
    config.memory_level = memoryLevel;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_on_close = false;
    config.checkpoint_after_recovery = false;
    require(db_.Open(config), "Cannot open disposable database");
    neug::LocalWalParser parser((path / "wal").string());
    versions_.init_ts(parser.last_ts(), 1);
    cache_ =
        std::make_unique<neug::execution::LocalQueryCache>(db_.GetQueryCache());
    connection_ = db_.Connect();
    logger_.open();
    reports_.emit("database_open", {{"path", path.string()}},
                  {{"open_count", 1}, {"memory_level", memoryLevel}});
  }
  ~Engine() {
    connection_.reset();
    logger_.close();
    db_.Close();
  }

  void bootstrap(const Json& statements) {
    auto start = Clock::now();
    for (const auto& statement : statements.GetArray()) {
      auto result = connection_->Query(statement.GetString());
      if (!result)
        throw std::runtime_error(result.error().ToString() + "\n" +
                                 statement.GetString());
    }
    reports_.emit(
        "bootstrap", {{"status", "passed"}},
        {{"statements", statements.Size()}, {"elapsed_ms", elapsed(start)}});
  }

  bool registrations(const Json& targets) {
    std::map<std::string, std::set<const neug::PatternMaterializedIndex*>>
        active;
    const auto& schema = db_.schema();
    auto& registry = db_.getFillIndexRegistry();
    registry.Rebuild();
    for (auto src : schema.get_vertex_label_ids())
      for (auto dst : schema.get_vertex_label_ids())
        for (auto edge : schema.get_edge_label_ids()) {
          if (!schema.exist(src, dst, edge))
            continue;
          for (const auto& maintainer : registry.GetMaintainers(edge, src, dst))
            active[upper(maintainer->target_name())].insert(maintainer.get());
        }
    bool ok = true;
    for (const auto& target : targets.GetArray()) {
      if (!target["node"].GetBool())
        materialized_edges_.insert(upper(str(target, "table")));
      auto name = upper(str(target, "target"));
      auto found = active.find(name);
      if (found == active.end() && target["derived"].GetBool()) {
        name = upper(str(target, "table")) + "(";
        for (const auto& column : target["columns"].GetArray()) {
          if (name.back() != '(')
            name += ",";
          name += upper(column.GetString());
        }
        found = active.find(name + ")");
      }
      const auto count = found == active.end() ? 0 : found->second.size();
      const bool required = requiredTarget(target);
      std::map<std::string, std::string> fields = {
          {"target", str(target, "target")},
          {"status", count ? "active" : "unregistered"},
          {"acceptance", required ? "required" : "excluded"}};
      if (target.HasMember("exclusion_reason"))
        fields["reason"] = str(target, "exclusion_reason");
      reports_.emit("registration", fields, {{"maintainers", count}});
      ok &= !required || count != 0;
    }
    return ok;
  }

  // The recovery driver uses the complete graph only for its tiny fixture.
  Focus fullFocus() {
    Focus result;
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    for (auto label : db_.schema().get_vertex_label_ids())
      for (auto vid : db_.graph().GetVertexSet(label, txn.timestamp()))
        result[upper(db_.schema().get_vertex_label_name(label))].insert(
            db_.graph().GetOid(label, vid, txn.timestamp()).as_int64());
    return result;
  }

  void finalCheckpoint() { db_.CreateFinalCheckpoint(); }

  Snapshot snapshot(const Focus& focus, bool includeSourceEdges = false) {
    Snapshot result;
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    neug::StorageReadInterface reader(db_.graph(), txn.timestamp());
    const auto& schema = db_.schema();
    auto canonical = [](const neug::Property& value) {
      return std::to_string(static_cast<int>(value.type())) + ":" +
             value.to_string();
    };
    for (const auto& [labelName, ids] : focus) {
      auto label = schema.get_vertex_label_id(labelName);
      for (auto oid : ids) {
        neug::vid_t vid;
        if (!reader.GetVertexIndex(label, neug::Property::from_int64(oid),
                                   vid) ||
            !db_.graph().IsValidLid(label, vid, txn.timestamp()))
          continue;
        const auto vertexKey = labelName + ":" + std::to_string(oid);
        std::string values;
        for (size_t p = 0; p < schema.get_vertex_properties(label).size();
             ++p) {
          const auto value = canonical(reader.GetVertexProperty(label, vid, p));
          values += std::to_string(value.size()) + ":" + value;
        }
        result["V:" + vertexKey].insert(values);
        for (auto other : schema.get_vertex_label_ids())
          for (auto edge : schema.get_edge_label_ids())
            for (bool outgoing : {true, false}) {
              // Source-edge preimages use the independent, bounded source
              // scope. Only materialized carriers belong in this snapshot.
              if (!includeSourceEdges && !materialized_edges_.contains(upper(
                                             schema.get_edge_label_name(edge))))
                continue;
              auto src = outgoing ? label : other;
              auto dst = outgoing ? other : label;
              if (!schema.exist(src, dst, edge))
                continue;
              auto view =
                  outgoing ? reader.GetGenericOutgoingGraphView(src, dst, edge)
                           : reader.GetGenericIncomingGraphView(dst, src, edge);
              auto edges = view.get_edges(vid);
              for (auto it = edges.begin(); it != edges.end(); ++it) {
                const auto otherKey =
                    upper(schema.get_vertex_label_name(other)) + ":" +
                    reader.GetVertexId(other, it.get_vertex()).to_string();
                const auto key = std::string(outgoing ? "O:" : "I:") +
                                 (outgoing ? vertexKey : otherKey) + "-" +
                                 upper(schema.get_edge_label_name(edge)) +
                                 "->" + (outgoing ? otherKey : vertexKey);
                std::string properties;
                for (size_t p = 0;
                     p < schema.get_edge_properties(src, dst, edge).size();
                     ++p) {
                  auto value =
                      canonical(reader.GetEdgeDataAccessor(src, dst, edge, p)
                                    .get_data(it));
                  properties += std::to_string(value.size()) + ":" + value;
                }
                result[key].insert(properties);
              }
            }
      }
    }
    return result;
  }

  bi_validation::SourceScope sourceScope(
      const bi_validation::SourceModel& model, const Json& event) {
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    neug::StorageReadInterface reader(db_.graph(), txn.timestamp());
    return model.scope(reader, event["operations"]);
  }

  bi_validation::SourceState sourceState(
      const bi_validation::SourceModel& model,
      const bi_validation::SourceScope& scope) {
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    neug::StorageReadInterface reader(db_.graph(), txn.timestamp());
    return model.capture(reader, scope);
  }

  bi_validation::SourceState expectedSource(
      const bi_validation::SourceModel& model,
      bi_validation::SourceState before, const Json& event) const {
    return model.expectedAfter(std::move(before), db_.schema(),
                               event["operations"]);
  }

  bool build(const Json& statement) {
    auto start = Clock::now();
    auto query = str(statement, "sql");
    try {
      auto result = connection_->Query(query);
      if (!result)
        throw std::runtime_error(result.error().ToString());
      reports_.emit("build",
                    {{"owner", str(statement, "owner")},
                     {"target", str(statement, "target")},
                     {"status", "passed"},
                     {"sql", query}},
                    {{"elapsed_ms", elapsed(start)}});
      return true;
    } catch (const std::exception& e) {
      reports_.emit("build",
                    {{"owner", str(statement, "owner")},
                     {"target", str(statement, "target")},
                     {"status", "failed"},
                     {"sql", query},
                     {"error", e.what()}},
                    {{"elapsed_ms", elapsed(start)}});
      return false;
    }
  }

  void cleanup(const Json& targets) {
    // Remove inherited definitions only in the disposable copy, before setup.
    auto result = connection_->Query("CALL show_indexes() RETURN *", "read");
    if (result) {
      for (size_t i = 0; i < result->length(); ++i) {
        auto table = cell(result->response().arrays(0), i).string;
        auto name = cell(result->response().arrays(1), i).string;
        auto dropped = connection_->Query("CALL drop_index('" + table + "', '" +
                                          name + "') RETURN *");
        require(static_cast<bool>(dropped),
                "Cannot drop inherited index " + name);
      }
    }
    db_.getFillIndexRegistry().Clear();
    for (const auto& target : targets.GetArray()) {
      std::string sql;
      if (target["derived"].GetBool())
        sql = "DROP TABLE IF EXISTS " + str(target, "table");
      else {
        for (const auto& col : target["columns"].GetArray()) {
          sql = "ALTER TABLE " + str(target, "table") + " DROP IF EXISTS " +
                col.GetString();
          auto dropped = connection_->Query(sql);
          require(static_cast<bool>(dropped),
                  "Cannot clean inherited property: " + sql);
        }
        continue;
      }
      auto dropped = connection_->Query(sql);
      require(static_cast<bool>(dropped),
              "Cannot clean inherited table: " + sql);
    }
  }

  bool transaction(const Json& event, const std::string& mode = "commit") {
    auto start = Clock::now();
    size_t completed = 0;
    db_.getFillIndexRegistry().ResetMaintenanceTiming();
    try {
      const auto timestamp = versions_.acquire_update_timestamp();
      neug::UpdateTransaction txn(db_.graph(), allocator_, logger_, versions_,
                                  *cache_, timestamp,
                                  &db_.getFillIndexRegistry());
      for (const auto& operation : event["operations"].GetArray()) {
        apply(txn, operation);
        ++completed;
        if (mode == "exception_abort" &&
            completed == std::max<size_t>(1, event["operations"].Size() / 2))
          throw InjectedAbort{};
      }
      if (mode == "explicit_abort")
        txn.Abort();
      else
        require(txn.Commit(), "Commit failed");
      auto timing = db_.getFillIndexRegistry().GetMaintenanceTiming();
      reports_.emit(
          mode == "commit" ? "transaction" : "rollback_transaction",
          {{"id", str(event, "id")},
           {"kind", str(event, "kind")},
           {"role",
            event["validation_sample"].GetBool() ? "sample" : "prerequisite"},
           {"mode", mode},
           {"status", mode == "commit" ? "committed" : "aborted"}},
          {{"operations", completed},
           {"elapsed_ms", elapsed(start)},
           {"maintenance_ns",
            static_cast<uint64_t>(timing.insert_ns + timing.delete_ns)}});
      return true;
    } catch (const InjectedAbort&) {
      reports_.emit("rollback_transaction",
                    {{"id", str(event, "id")},
                     {"kind", str(event, "kind")},
                     {"mode", mode},
                     {"status", "aborted"}},
                    {{"completed_operations", completed},
                     {"elapsed_ms", elapsed(start)}});
      return true;
    } catch (const std::exception& e) {
      reports_.emit(
          mode == "commit" ? "transaction" : "rollback_transaction",
          {{"id", str(event, "id")},
           {"kind", str(event, "kind")},
           {"role",
            event["validation_sample"].GetBool() ? "sample" : "prerequisite"},
           {"status", "failed"},
           {"mode", mode},
           {"error", e.what()}},
          {{"completed_operations", completed},
           {"elapsed_ms", elapsed(start)}});
      return false;
    }
  }

  // No oracle, report I/O, rollback probe, or JSON parsing in the timed span.
  // Both benchmark variants deliberately use the same exclusive TP interface.
  TransactionTiming benchmarkTransaction(const Json& event) {
    auto& registry = db_.getFillIndexRegistry();
    registry.ResetMaintenanceTiming();
    neug::FillMaintenanceProfiler::Begin();
    TransactionTiming result;
    neug::FillMaintenanceMeasurement maintenance;
    try {
      const auto start = Clock::now();
      {
        const auto timestamp = versions_.acquire_update_timestamp();
        neug::UpdateTransaction txn(db_.graph(), allocator_, logger_, versions_,
                                    *cache_, timestamp, &registry);
        for (const auto& operation : event["operations"].GetArray())
          apply(txn, operation);
        const auto commitStart = Clock::now();
        require(txn.Commit(), "Benchmark commit failed");
        result.commit_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                               Clock::now() - commitStart).count();
      }
      result.total_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                            Clock::now() - start).count();
    } catch (...) {
      neug::FillMaintenanceProfiler::End();
      throw;
    }
    maintenance = neug::FillMaintenanceProfiler::End();
    require(maintenance.wall_ns >= 0 &&
                static_cast<uint64_t>(maintenance.wall_ns) <= result.total_ns,
            "Maintainer wall time exceeds transaction wall time");
    result.maintenance_ns = maintenance.wall_ns;
    result.pure_transaction_ns = result.total_ns - result.maintenance_ns;
    result.maintenance_callbacks = maintenance.callbacks;
    result.outermost_callbacks = maintenance.outermost_callbacks;
    const auto inclusive = registry.GetMaintenanceTiming();
    result.inclusive_edge_callback_ns = inclusive.insert_ns + inclusive.delete_ns;
    return result;
  }

  bool hasMaintainers() { return !db_.getFillIndexRegistry().empty(); }

  Focus focus(const Json& event) {
    Focus result;
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    neug::StorageReadInterface reader(db_.graph(), txn.timestamp());
    const auto& schema = db_.schema();
    auto neighbors = [&](const std::string& labelName, int64_t oid,
                         const std::string& relation, bool outgoing) {
      std::vector<std::pair<std::string, int64_t>> found;
      const auto label = schema.get_vertex_label_id(labelName);
      neug::vid_t vid;
      if (!reader.GetVertexIndex(label, neug::Property::from_int64(oid), vid))
        return found;
      for (auto edge : schema.get_edge_label_ids()) {
        if (!relation.empty() &&
            upper(schema.get_edge_label_name(edge)) != relation)
          continue;
        for (auto other : schema.get_vertex_label_ids()) {
          if (!schema.exist(outgoing ? label : other, outgoing ? other : label,
                            edge))
            continue;
          auto view =
              outgoing ? reader.GetGenericOutgoingGraphView(label, other, edge)
                       : reader.GetGenericIncomingGraphView(label, other, edge);
          auto edges = view.get_edges(vid);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            auto name = upper(schema.get_vertex_label_name(other));
            auto id = reader.GetVertexId(other, it.get_vertex()).as_int64();
            found.emplace_back(name, id);
            result[name].insert(id);
          }
        }
      }
      return found;
    };
    bool replyChanged = false;
    for (const auto& op : event["operations"].GetArray()) {
      const auto action = str(op, "op");
      if (action.ends_with("vertex")) {
        const auto name = upper(str(op, "label"));
        const auto id = op["id"].GetInt64();
        result[name].insert(id);
        if (action == "delete_vertex") {
          neighbors(name, id, "", true);
          neighbors(name, id, "", false);
        }
        replyChanged = true;
      } else {
        result[upper(str(op, "src_label"))].insert(op["src"].GetInt64());
        result[upper(str(op, "dst_label"))].insert(op["dst"].GetInt64());
        replyChanged |= upper(str(op, "label")) == "REPLYOF";
      }
    }
    std::vector<std::pair<std::string, int64_t>> messages;
    for (const auto* label : {"COMMENT", "POST"})
      for (auto oid : result[label])
        messages.emplace_back(label, oid);
    // Include descendants whose root can change, then their ancestors,
    // creators and containing forums. This uses only the source relations.
    if (replyChanged) {
      std::set<std::pair<std::string, int64_t>> seen(messages.begin(),
                                                     messages.end());
      for (size_t i = 0; i < messages.size(); ++i)
        for (const auto& child :
             neighbors(messages[i].first, messages[i].second, "REPLYOF", false))
          if (seen.insert(child).second)
            messages.push_back(child);
    }
    std::set<std::pair<std::string, int64_t>> seen(messages.begin(),
                                                   messages.end());
    for (size_t i = 0; i < messages.size(); ++i) {
      const auto [name, oid] = messages[i];
      neighbors(name, oid, "HASCREATOR", true);
      neighbors(name, oid, "CONTAINEROF", false);
      for (const auto& parent : neighbors(name, oid, "REPLYOF", true))
        if (seen.insert(parent).second)
          messages.push_back(parent);
    }
    // Both orientations of KNOWS may carry values for the affected people.
    const auto people = result["PERSON"];
    for (auto oid : people) {
      neighbors("PERSON", oid, "KNOWS", true);
      neighbors("PERSON", oid, "KNOWS", false);
    }
    return result;
  }

  bool verify(const Json& target, const std::string& phase,
              const Focus* focus = nullptr) {
    struct ReclaimPages {
      ~ReclaimPages() { releaseOraclePages(); }
    } reclaim;
    auto start = Clock::now();
    const auto targetName = str(target, "target");
    const auto scope = focus ? "affected_anchors" : "full";
    const bool batch = focus && targetName == "BI4_MESSAGE_COUNT()" &&
                       target.HasMember("batch_anchors") &&
                       target["batch_anchors"].GetBool();
    const auto oracleMode = !focus ? "full_source"
                            : batch ? "parameterized_forum_batch"
                                    : "parameterized_primary_key";
    const auto acceptance = requiredTarget(target) ? "required" : "excluded";
    const auto rssBefore = residentKiB();
    reports_.emit(
        "verify_start",
        {{"target", targetName},
         {"phase", phase},
         {"scope", scope},
         {"oracle_mode", oracleMode}},
        {{"rss_kib", rssBefore}, {"peak_rss_kib", peakResidentKiB()}});
    uint64_t differences = 0, actualRows = 0, defaults = 0, expectedRows = 0;
    uint64_t anchorQueries = 0, anchorKeys = 0, maxReferenceRows = 0;
    std::vector<std::string> details;
    try {
      // All partitions use one fresh TP read timestamp. No materialized index
      // is used by the source query, and the full checks retain the full query.
      neug::ReadTransaction txn(db_.graph(), versions_,
                                versions_.acquire_read_timestamp());
      neug::StorageReadInterface reader(db_.graph(), txn.timestamp());
      auto& graph = db_.graph();
      const auto& schema = db_.schema();
      const bool node = target["node"].GetBool();
      const bool derived = target["derived"].GetBool();
      const size_t keyColumns = node ? 2 : 4;
      auto note = [&](const std::string& message) {
        ++differences;
        if (details.size() < 20)
          details.push_back(message);
      };
      auto keyText = [&](const OracleKey& key) {
        auto result = upper(schema.get_vertex_label_name(key.sourceLabel)) +
                      ":" + std::to_string(key.source) + "|";
        if (!node)
          result += upper(schema.get_vertex_label_name(key.destinationLabel)) +
                    ":" + std::to_string(key.destination) + "|";
        return result;
      };
      using Anchor = std::pair<neug::label_t, int64_t>;
      auto partition = [&](const std::string& oracle,
                           const std::optional<Anchor>& anchor,
                           const std::set<int64_t>* anchorBatch) {
        auto cached = cache_->Get(schema, oracle);
        if (!cached)
          throw std::runtime_error(cached.error().ToString());
        neug::execution::ParamsMap params;
        params.insert_or_assign(neug::execution::kInternalNumThreadsParam,
                                neug::execution::Value::INT32(1));
        if (anchorBatch) {
          std::vector<neug::execution::Value> ids;
          ids.reserve(anchorBatch->size());
          for (auto oid : *anchorBatch)
            ids.push_back(neug::execution::Value::INT64(oid));
          params.insert_or_assign(
              "validation_anchors",
              neug::execution::Value::LIST(neug::DataType::INT64,
                                           std::move(ids)));
        } else if (anchor) {
          params.insert_or_assign(
              "validation_anchor",
              neug::execution::Value::INT64(anchor->second));
        }
        auto output = (*cached)->pipeline.Execute(
            reader, neug::execution::Context{}, params, nullptr);
        if (!output)
          throw std::runtime_error(output.error().ToString());
        ++anchorQueries;
        const auto rowCount = output->row_num();
        expectedRows += rowCount;
        maxReferenceRows = std::max<uint64_t>(maxReferenceRows, rowCount);
        require(output->tag_ids.size() == keyColumns + target["columns"].Size(),
                "Unexpected oracle result width");
        auto value = [&](size_t column, size_t row) {
          const auto col = output->get(output->tag_ids[column]);
          return col->has_value(row) ? cell(col->get_elem(row)) : Cell{};
        };
        auto referenceValues = [&](size_t row) {
          Values values;
          for (size_t column = keyColumns; column < output->tag_ids.size();
               ++column)
            values.push_back(value(column, row));
          return values;
        };
        // Store only compact identity -> output row. The Context is the sole
        // owner of reference values: no protobuf or copied string/value table.
        constexpr size_t seenBit = size_t{1} << (sizeof(size_t) * 8 - 1);
        constexpr size_t defaultRow = std::numeric_limits<size_t>::max();
        require(rowCount < seenBit,
                "Oracle result row count exceeds marker range");
        std::unordered_map<OracleKey, size_t, OracleKeyHash> expected;
        expected.reserve(rowCount);
        for (size_t row = 0; row < rowCount; ++row) {
          const auto sourceLabel = value(0, row);
          const auto sourceId = value(1, row);
          require(
              sourceLabel.kind == Cell::String && sourceId.kind == Cell::Number,
              "Null or invalid oracle source key");
          OracleKey key;
          key.sourceLabel =
              schema.get_vertex_label_id(upper(sourceLabel.string));
          key.source = static_cast<int64_t>(sourceId.number);
          if (!node) {
            const auto destinationLabel = value(2, row);
            const auto destinationId = value(3, row);
            require(destinationLabel.kind == Cell::String &&
                        destinationId.kind == Cell::Number,
                    "Null or invalid oracle destination key");
            key.destinationLabel =
                schema.get_vertex_label_id(upper(destinationLabel.string));
            key.destination = static_cast<int64_t>(destinationId.number);
          }
          require(!anchor ||
                      (key.sourceLabel == anchor->first &&
                       (anchorBatch ? anchorBatch->contains(key.source)
                                    : key.source == anchor->second)),
                  "Parameterized oracle returned an out-of-scope anchor");
          if (!expected.emplace(key, row).second)
            note("duplicate reference key " + keyText(key));
        }
        auto compare = [&](const OracleKey& key, const Values& actual,
                           const Values& defaultValues) {
          ++actualRows;
          auto found = expected.find(key);
          if (found == expected.end()) {
            if (derived)
              note("unexpected materialized edge " + keyText(key) +
                   " actual=" + repr(actual));
            else {
              ++defaults;
              if (actual != defaultValues)
                note(keyText(key) + " expected(default)=" +
                     repr(defaultValues) + " actual=" + repr(actual));
            }
            // Nodes are enumerated once by the vertex set. Edge carriers may
            // repeat; remember even default-only edges to reject duplicates.
            if (!node)
              expected.emplace(key, defaultRow);
            return;
          }
          if (found->second == defaultRow || (found->second & seenBit)) {
            note("duplicate materialized key " + keyText(key));
            return;
          }
          const auto row = found->second;
          bool same = true;
          for (size_t column = 0; column < actual.size(); ++column)
            same &= actual[column] == value(keyColumns + column, row);
          if (!same)
            note(keyText(key) + " expected=" + repr(referenceValues(row)) +
                 " actual=" + repr(actual));
          found->second |= seenBit;
        };
        // Iterate actual rows directly. Full checks never allocate another
        // vector containing every live vertex; scoped checks visit exactly the
        // selected source anchors, whether queried individually or as a batch.
        auto vertices = [&](neug::label_t label, const auto& visit) {
          if (anchor) {
            if (label != anchor->first)
              return;
            auto visitOid = [&](int64_t oid) {
              neug::vid_t vid;
              if (reader.GetVertexIndex(label, neug::Property::from_int64(oid),
                                        vid))
                visit(vid);
            };
            if (anchorBatch) {
              for (auto oid : *anchorBatch)
                visitOid(oid);
            } else {
              visitOid(anchor->second);
            }
          } else {
            for (auto vid : graph.GetVertexSet(label, txn.timestamp()))
              visit(vid);
          }
        };
        auto key = [&](neug::label_t label, neug::vid_t vid) {
          OracleKey result;
          result.sourceLabel = label;
          result.source = reader.GetVertexId(label, vid).as_int64();
          return result;
        };
        if (node) {
          const auto label = schema.get_vertex_label_id(str(target, "table"));
          const auto names = schema.get_vertex_property_names(label);
          const auto& defaultProps =
              schema.get_vertex_default_property_values(label);
          std::vector<size_t> propertyIds;
          Values defaultValues;
          for (const auto& column : target["columns"].GetArray()) {
            const auto found =
                std::find(names.begin(), names.end(), column.GetString());
            require(found != names.end(), "Missing materialized column");
            const auto id = static_cast<size_t>(found - names.begin());
            propertyIds.push_back(id);
            defaultValues.push_back(cell(defaultProps[id]));
          }
          Values actual(propertyIds.size());
          vertices(label, [&](neug::vid_t vid) {
            for (size_t p = 0; p < propertyIds.size(); ++p)
              actual[p] =
                  cell(reader.GetVertexProperty(label, vid, propertyIds[p]));
            compare(key(label, vid), actual, defaultValues);
          });
        } else {
          const auto edge = schema.get_edge_label_id(str(target, "table"));
          for (auto src : schema.get_vertex_label_ids())
            for (auto dst : schema.get_vertex_label_ids()) {
              if (!schema.exist(src, dst, edge) ||
                  (anchor && src != anchor->first))
                continue;
              const auto names = schema.get_edge_property_names(src, dst, edge);
              const auto& defaultProps =
                  schema.get_edge_default_property_values(src, dst, edge);
              std::vector<neug::EdgeDataAccessor> accessors;
              Values defaultValues;
              for (const auto& column : target["columns"].GetArray()) {
                const auto found =
                    std::find(names.begin(), names.end(), column.GetString());
                require(found != names.end(),
                        "Missing materialized edge column");
                const auto id = static_cast<size_t>(found - names.begin());
                accessors.push_back(
                    graph.GetEdgeDataAccessor(src, dst, edge, id));
                defaultValues.push_back(cell(defaultProps[id]));
              }
              auto view = graph.GetGenericOutgoingGraphView(src, dst, edge,
                                                            txn.timestamp());
              Values actual(accessors.size());
              vertices(src, [&](neug::vid_t vid) {
                auto edges = view.get_edges(vid);
                for (auto it = edges.begin(); it != edges.end(); ++it) {
                  for (size_t p = 0; p < accessors.size(); ++p)
                    actual[p] = cell(accessors[p].get_data(it));
                  auto rowKey = key(src, vid);
                  rowKey.destinationLabel = dst;
                  rowKey.destination =
                      reader.GetVertexId(dst, it.get_vertex()).as_int64();
                  compare(rowKey, actual, defaultValues);
                }
              });
            }
        }
        for (const auto& [key, row] : expected)
          if (row != defaultRow && !(row & seenBit))
            note("missing materialized row " + keyText(key) +
                 " expected=" + repr(referenceValues(row)));
      };
      if (focus) {
        for (const auto& labelValue : target["anchor_labels"].GetArray()) {
          const auto labelName = upper(labelValue.GetString());
          const auto found = focus->find(labelName);
          if (found == focus->end())
            continue;
          anchorKeys += found->second.size();
          const auto label = schema.get_vertex_label_id(labelName);
          const auto oracle = anchoredOracle(target, labelName, batch);
          if (batch) {
            std::set<int64_t> liveIds;
            for (auto oid : found->second) {
              neug::vid_t vid;
              if (reader.GetVertexIndex(label, neug::Property::from_int64(oid),
                                       vid))
                liveIds.insert(oid);
            }
            // Preserve the scalar oracle's missing/deleted-anchor behavior,
            // including avoiding an empty LIST parameter with unknown type.
            if (!liveIds.empty())
              partition(oracle, Anchor{label, 0}, &liveIds);
            continue;
          }
          for (auto oid : found->second) {
            neug::vid_t vid;
            if (!reader.GetVertexIndex(label, neug::Property::from_int64(oid),
                                       vid))
              continue;
            partition(oracle, Anchor{label, oid}, nullptr);
            if (anchorQueries % 512 == 0) {
              releaseOraclePages();
              reports_.emit(
                  "verify_progress",
                  {{"target", targetName}, {"phase", phase}, {"scope", scope}},
                  {{"anchor_queries", anchorQueries},
                   {"rss_kib", residentKiB()},
                   {"peak_rss_kib", peakResidentKiB()},
                   {"elapsed_ms", elapsed(start)}});
            }
          }
        }
      } else {
        partition(str(target, "oracle"), std::nullopt, nullptr);
      }
      releaseOraclePages();
      reports_.emit(
          "verify",
          {{"target", targetName},
           {"phase", phase},
           {"scope", scope},
           {"acceptance", acceptance},
           {"oracle_mode", oracleMode},
           {"status", differences ? "failed" : "passed"}},
          {{"reference_rows", expectedRows},
           {"actual_rows", actualRows},
           {"default_rows", defaults},
           {"mismatches", differences},
           {"anchor_keys", anchorKeys},
           {"anchor_queries", anchorQueries},
           {"max_reference_rows", maxReferenceRows},
           {"empty_scope", focus && anchorKeys == 0 ? 1 : 0},
           {"rss_kib_before", rssBefore},
           {"rss_kib_after", residentKiB()},
           {"peak_rss_kib", peakResidentKiB()},
           {"elapsed_ms", elapsed(start)}},
          details);
      return differences == 0;
    } catch (const std::exception& e) {
      releaseOraclePages();
      reports_.emit("verify",
                    {{"target", targetName},
                     {"phase", phase},
                     {"scope", scope},
                     {"oracle_mode", oracleMode},
                     {"acceptance", acceptance},
                     {"status", "error"},
                     {"error", e.what()}},
                    {{"anchor_queries", anchorQueries},
                     {"rss_kib_after", residentKiB()},
                     {"peak_rss_kib", peakResidentKiB()},
                     {"elapsed_ms", elapsed(start)}});
      return false;
    }
  }

 private:
  neug::vid_t resolve(neug::UpdateTransaction& txn, const std::string& name,
                      int64_t oid) {
    auto label = txn.schema().get_vertex_label_id(name);
    neug::vid_t vid;
    require(txn.GetVertexIndex(label, neug::Property::from_int64(oid), vid) &&
                txn.graph().IsValidLid(label, vid, txn.timestamp()),
            "Missing endpoint " + name + ":" + std::to_string(oid));
    return vid;
  }
  void apply(neug::UpdateTransaction& txn, const Json& op) {
    const auto action = str(op, "op");
    const auto& schema = txn.schema();
    if (action == "delete_vertex") {
      const auto label = schema.get_vertex_label_id(str(op, "label"));
      auto vid = resolve(txn, str(op, "label"), op["id"].GetInt64());
      require(txn.DeleteVertex(label, vid), "DeleteVertex failed");
      return;
    }
    const bool vertex = action == "insert_vertex";
    const auto src =
        schema.get_vertex_label_id(str(op, vertex ? "label" : "src_label"));
    neug::label_t dst = 0, edge = 0;
    neug::vid_t source = 0, destination = 0;
    if (!vertex) {
      dst = schema.get_vertex_label_id(str(op, "dst_label"));
      edge = schema.get_edge_label_id(str(op, "label"));
      source = resolve(txn, str(op, "src_label"), op["src"].GetInt64());
      destination = resolve(txn, str(op, "dst_label"), op["dst"].GetInt64());
    }
    if (action == "delete_edge") {
      bool found = false;
      auto view = txn.graph().GetGenericOutgoingGraphView(src, dst, edge,
                                                          txn.timestamp());
      auto edges = view.get_edges(source);
      for (auto it = edges.begin(); it != edges.end(); ++it)
        if (it.get_vertex() == destination)
          found = true;
      require(found, "Missing edge before deletion: " + text(op));
      require(txn.DeleteEdges(src, source, dst, destination, edge),
              "DeleteEdges failed");
      return;
    }
    const auto names = vertex ? schema.get_vertex_property_names(src)
                              : schema.get_edge_property_names(src, dst, edge);
    const auto types = vertex ? schema.get_vertex_properties(src)
                              : schema.get_edge_properties(src, dst, edge);
    auto values = vertex
                      ? schema.get_vertex_default_property_values(src)
                      : schema.get_edge_default_property_values(src, dst, edge);
    if (op.HasMember("properties")) {
      for (const auto& member : op["properties"].GetObject()) {
        auto found =
            std::find(names.begin(), names.end(), member.name.GetString());
        require(found != names.end(), "Unknown source property " +
                                          std::string(member.name.GetString()));
        const size_t i = found - names.begin();
        // parse_property_from_string borrows VARCHAR storage; passing a
        // const char* through an implicit std::string would leave it dangling.
        values[i] =
            types[i].id() == neug::DataTypeId::kVarchar
                ? neug::Property::from_string_view(member.value.GetString())
                : neug::parse_property_from_string(types[i].id(),
                                                   member.value.GetString());
      }
    }
    if (vertex) {
      neug::vid_t vid;
      require(!txn.GetVertexIndex(
                  src, neug::Property::from_int64(op["id"].GetInt64()), vid),
              "Vertex already exists");
      require(
          txn.AddVertex(src, neug::Property::from_int64(op["id"].GetInt64()),
                        values, vid),
          "AddVertex failed");
    } else
      require(txn.AddEdge(src, source, dst, destination, edge, values),
              "AddEdge failed");
  }
  neug::NeugDB db_;
  neug::LocalWalWriter logger_;
  neug::Allocator allocator_;
  neug::TPVersionManager versions_;
  std::unique_ptr<neug::execution::LocalQueryCache> cache_;
  std::shared_ptr<neug::Connection> connection_;
  Reports& reports_;
  std::set<std::string> materialized_edges_;
};

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  FLAGS_minloglevel = 1;
  if (argc != 3) {
    std::cerr
        << "Usage: verify_bi_social_transactions DISPOSABLE_DB REPORT_DIR\n";
    return 2;
  }
  // The BI scripts intentionally contain computed-value materializations.
  setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1", 1);
  setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
  unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
  Reports reports(argv[2]);
  size_t errors = 0, samples = 0, committed = 0;
  try {
    auto config = parse(load(fs::path(argv[2]) / "validation_input.json"));
    Engine engine(argv[1], reports, validationMemoryLevel(config));
    if (config.HasMember("bootstrap"))
      engine.bootstrap(config["bootstrap"]);
    engine.cleanup(config["targets"]);
    for (const auto& statement : config["build"].GetArray())
      if (!engine.build(statement))
        ++errors;
    if (!engine.registrations(config["targets"]))
      ++errors;
    for (const auto& target : config["targets"].GetArray()) {
      const bool ok = engine.verify(target, "baseline");
      if (!ok && requiredTarget(target))
        ++errors;
    }
    const bool fullPerTransaction = config.HasMember("full_per_transaction") &&
                                    config["full_per_transaction"].GetBool();
    const size_t abortEvery =
        config.HasMember("abort_every") ? config["abort_every"].GetUint64() : 0;
    const bi_validation::SourceModel sourceModel(config["targets"]);
    std::ifstream input(fs::path(argv[2]) / "samples.jsonl");
    require(input.good(), "Cannot read samples.jsonl");
    std::string line;
    size_t transactions = 0;
    bool stopped = errors != 0;
    while (!stopped && std::getline(input, line)) {
      auto event = parse(line);
      ++transactions;
      const bool sample = event["validation_sample"].GetBool();
      auto focus = engine.focus(event);
      auto before = engine.snapshot(focus);
      const auto sourceScope = engine.sourceScope(sourceModel, event);
      const auto sourceBefore = engine.sourceState(sourceModel, sourceScope);
      const auto sourceExpected =
          engine.expectedSource(sourceModel, sourceBefore, event);
      std::set<std::string> relations;
      bool vertex = false;
      for (const auto& op : event["operations"].GetArray()) {
        if (str(op, "op").ends_with("vertex"))
          vertex = true;
        else
          relations.insert(upper(str(op, "label")));
      }
      bool changed = true;
      while (changed) {
        changed = false;
        for (const auto& target : config["targets"].GetArray())
          if (target["derived"].GetBool())
            for (const auto& dependency : target["dependencies"].GetArray())
              if (relations.contains(dependency.GetString()))
                changed |= relations.insert(str(target, "table")).second;
      }
      auto verifyAffected = [&](const std::string& phase, bool all) {
        bool passed = true;
        for (const auto& target : config["targets"].GetArray()) {
          bool affected = all || vertex || fullPerTransaction;
          for (const auto& dependency : target["dependencies"].GetArray())
            affected |= relations.contains(dependency.GetString());
          affected |= !target["node"].GetBool() &&
                      relations.contains(str(target, "table"));
          if (affected) {
            const bool ok = engine.verify(
                target, phase, fullPerTransaction ? nullptr : &focus);
            if (!ok && requiredTarget(target))
              passed = false;
          }
        }
        return passed;
      };
      // An abort probe must restore both the source graph and materialized
      // values. Do not continue after any failure: residual state must never
      // contaminate a later transaction's result.
      if (abortEvery && sample && samples % abortEvery == 0) {
        for (const auto* mode : {"exception_abort", "explicit_abort"}) {
          const bool executed = engine.transaction(event, mode);
          std::vector<std::string> differences;
          auto delta =
              changedRows(before, engine.snapshot(focus), &differences);
          const auto sourceDelta = bi_validation::SourceModel::differences(
              sourceBefore, engine.sourceState(sourceModel, sourceScope),
              differences);
          const bool indexes =
              verifyAffected(str(event, "id") + ":" + mode, true);
          const bool ok = executed && delta == 0 && sourceDelta == 0 && indexes;
          reports.emit("rollback",
                       {{"id", str(event, "id")},
                        {"kind", str(event, "kind")},
                        {"mode", mode},
                        {"status", ok ? "passed" : "failed"}},
                       {{"changed_state_rows", delta + sourceDelta},
                        {"changed_source_rows", sourceDelta}},
                       differences);
          if (!ok) {
            ++errors;
            stopped = true;
            break;
          }
        }
      }
      if (stopped)
        break;
      if (sample)
        ++samples;
      const bool ok = engine.transaction(event);
      if (sample && ok)
        ++committed;
      if (!ok) {
        std::vector<std::string> differences;
        const auto delta =
            changedRows(before, engine.snapshot(focus), &differences);
        reports.emit(
            "failed_transaction_rollback",
            {{"id", str(event, "id")}, {"status", delta ? "failed" : "passed"}},
            {{"changed_state_rows", delta}}, differences);
      }
      std::vector<std::string> sourceDifferences;
      const auto sourceActual = engine.sourceState(sourceModel, sourceScope);
      const auto sourceMismatch = bi_validation::SourceModel::differences(
          ok ? sourceExpected : sourceBefore, sourceActual, sourceDifferences);
      reports.emit("source_verify",
                   {{"id", str(event, "id")},
                    {"kind", str(event, "kind")},
                    {"status", sourceMismatch ? "failed" : "passed"}},
                   {{"mismatches", sourceMismatch}}, sourceDifferences);
      if (ok) {
        std::vector<std::string> changedSource;
        const auto sourceDelta = bi_validation::SourceModel::differences(
            sourceBefore, sourceActual, changedSource);
        const auto materializedDelta =
            changedRows(before, engine.snapshot(focus));
        reports.emit("transaction_effect",
                     {{"id", str(event, "id")}, {"kind", str(event, "kind")}},
                     {{"changed_state_rows", sourceDelta + materializedDelta},
                      {"changed_source_rows", sourceDelta},
                      {"changed_materialized_rows", materializedDelta}});
      }
      for (const auto& [label, ids] : engine.focus(event))
        focus[label].insert(ids.begin(), ids.end());
      const bool indexes = verifyAffected(str(event, "id"), !ok);
      reports.emit(
          "transaction_validation",
          {{"id", str(event, "id")},
           {"kind", str(event, "kind")},
           {"role", sample ? "sample" : "prerequisite"},
           {"status", ok && indexes && !sourceMismatch ? "passed" : "failed"}});
      if (!ok || !indexes || sourceMismatch) {
        ++errors;
        stopped = true;
      }
    }
    if (stopped)
      reports.emit("stopped",
                   {{"reason",
                     "Fail fast: build, registration, transaction, rollback or "
                     "index verification failed"}},
                   {{"transactions_attempted", transactions}});
    for (const auto& target : config["targets"].GetArray()) {
      const bool ok = engine.verify(target, "final");
      if (!ok && requiredTarget(target))
        ++errors;
    }
    reports.emit("finished", {{"status", errors ? "failed" : "passed"}},
                 {{"errors", errors},
                  {"samples_attempted", samples},
                  {"samples_committed", committed}});
  } catch (const std::exception& e) {
    reports.emit("fatal", {{"error", e.what()}});
    return 2;
  }
  return errors ? 1 : 0;
}
