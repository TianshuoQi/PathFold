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
#include "bi_cases.h"

#include <unistd.h>

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <vector>

#include "glog/logging.h"
#include "neug/compiler/gopt/g_constants.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "rapidjson/stringbuffer.h"
#include "rapidjson/writer.h"

namespace {

using Clock = std::chrono::steady_clock;
constexpr const char* kRewrite =
    "Successfully applied index rewrite with index:";

std::string lower(std::string text) {
  std::transform(text.begin(), text.end(), text.begin(),
                 [](unsigned char c) { return std::tolower(c); });
  return text;
}

class Capture {
 public:
  Capture() : file_(std::tmpfile()), saved_(::dup(STDERR_FILENO)) {
    google::FlushLogFiles(google::INFO);
    std::fflush(stderr);
    if (!file_ || saved_ < 0 || ::dup2(::fileno(file_), STDERR_FILENO) < 0)
      throw std::runtime_error("Cannot capture native rewrite diagnostics");
  }
  ~Capture() {
    restore();
    if (saved_ >= 0)
      ::close(saved_);
    if (file_)
      std::fclose(file_);
  }
  std::string finish() {
    restore();
    std::rewind(file_);
    std::string result;
    char buffer[8192];
    while (const auto n = std::fread(buffer, 1, sizeof(buffer), file_))
      result.append(buffer, n);
    return result;
  }

 private:
  void restore() {
    if (!active_)
      return;
    google::FlushLogFiles(google::INFO);
    std::fflush(stderr);
    ::dup2(saved_, STDERR_FILENO);
    active_ = false;
  }
  FILE* file_;
  int saved_;
  bool active_ = true;
};

struct Check {
  std::string name;
  bool pass;
  std::string detail;
  size_t rows = 0;
  size_t rewrites = 0;
};

class Report {
 public:
  Report(std::string index, std::string path)
      : index_(std::move(index)),
        path_(std::move(path)),
        started_(Clock::now()) {}

  void add(std::string name, bool pass, std::string detail = {},
           size_t rows = 0, size_t rewrites = 0) {
    checks_.push_back(
        {std::move(name), pass, std::move(detail), rows, rewrites});
    const auto& check = checks_.back();
    std::cout << (pass ? "PASS " : "FAIL ") << check.name << " rows=" << rows
              << " rewrites=" << rewrites << " " << check.detail << std::endl;
    save();  // Keep completed checks even if a later engine call crashes.
  }

  bool ok() const {
    return !checks_.empty() &&
           std::all_of(checks_.begin(), checks_.end(),
                       [](const auto& c) { return c.pass; });
  }

  void save(bool complete = false) const {
    rapidjson::StringBuffer buffer;
    rapidjson::Writer<rapidjson::StringBuffer> out(buffer);
    out.StartObject();
    out.Key("index");
    out.String(index_.c_str());
    out.Key("status");
    out.String(ok() ? "pass" : "fail");
    out.Key("complete");
    out.Bool(complete);
    out.Key("elapsed_seconds");
    out.Double(std::chrono::duration<double>(Clock::now() - started_).count());
    out.Key("checks");
    out.StartArray();
    for (const auto& c : checks_) {
      out.StartObject();
      out.Key("name");
      out.String(c.name.c_str());
      out.Key("status");
      out.String(c.pass ? "pass" : "fail");
      out.Key("detail");
      out.String(c.detail.c_str());
      out.Key("rows");
      out.Uint64(c.rows);
      out.Key("rewrites");
      out.Uint64(c.rewrites);
      out.EndObject();
    }
    out.EndArray();
    out.EndObject();
    const auto temporary = path_ + ".tmp";
    std::ofstream file(temporary);
    if (!file)
      throw std::runtime_error("Cannot write report: " + temporary);
    file << buffer.GetString() << '\n';
    file.close();
    if (!file)
      throw std::runtime_error("Cannot finish report: " + temporary);
    std::filesystem::rename(temporary, path_);
  }

 private:
  std::string index_, path_;
  Clock::time_point started_;
  std::vector<Check> checks_;
};

struct Database {
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
  std::unique_ptr<inc_test::DirectMutator> mutator;
  std::string path;

  explicit Database(std::string directory) : path(std::move(directory)) {
    open();
  }
  void open() {
    db = std::make_unique<neug::NeugDB>();
    if (!db->Open(path, 4, neug::DBMode::READ_WRITE, "gopt", false, true, false,
                  false))
      throw std::runtime_error("Cannot open copied database: " + path);
    connection = db->Connect();
    mutator = std::make_unique<inc_test::DirectMutator>(*db);
  }
  void close(bool checkpoint = false) {
    if (!connection)
      return;
    connection->Close();
    connection.reset();
    if (checkpoint)
      db->CreateFinalCheckpoint();
    db->Close();
    // Reinserted edge properties remain allocated until the graph is closed.
    mutator.reset();
    // Close retains the query cache and its planner. Destroy the whole instance
    // before another Open can register a new compiler metadata manager.
    db.reset();
  }
  ~Database() { close(); }
};

void appendPart(std::string& target, const std::string& value) {
  target += std::to_string(value.size()) + ":";
  target += value;
}

template <class T>
std::string bits(const T& value) {
  return std::string(reinterpret_cast<const char*>(&value), sizeof(T));
}

bool valid(const std::string& bitmap, size_t row) {
  return bitmap.empty() ||
         (row / 8 < bitmap.size() &&
          (static_cast<unsigned char>(bitmap[row / 8]) & (1U << (row % 8))));
}

template <class Array>
std::string primitive(const Array& array, size_t row) {
  if (!valid(array.validity(), row))
    return "N";
  if (row >= static_cast<size_t>(array.values_size()))
    throw std::runtime_error("Malformed response array");
  auto value = array.values(static_cast<int>(row));
  if constexpr (std::is_same_v<decltype(value), std::string>)
    return "V" + value;
  else
    return "V" + bits(value);
}

std::string cell(const neug::Array& array, size_t row) {
  std::string value;
  switch (array.typed_array_case()) {
#define CELL(Case, field)                  \
  case neug::Array::Case:                  \
    value = primitive(array.field(), row); \
    break
    CELL(kInt32Array, int32_array);
    CELL(kUint32Array, uint32_array);
    CELL(kInt64Array, int64_array);
    CELL(kUint64Array, uint64_array);
    CELL(kFloatArray, float_array);
    CELL(kDoubleArray, double_array);
    CELL(kStringArray, string_array);
    CELL(kBoolArray, bool_array);
    CELL(kTimestampArray, timestamp_array);
    CELL(kDateArray, date_array);
    CELL(kIntervalArray, interval_array);
#undef CELL
  default:
    throw std::runtime_error(
        "Verifier requires scalar projections; graph/list values need explicit "
        "ID projections");
  }
  return std::to_string(array.typed_array_case()) + ":" + value;
}

struct Snapshot {
  std::vector<std::string> rows, names, display;
  std::vector<int> types;
  std::vector<std::string> indexes;
};

using OracleResults = std::unordered_map<std::string, Snapshot>;

Snapshot query(Database& database, const std::string& statement,
               OracleResults* phaseResults = nullptr) {
  if (phaseResults) {
    const auto found = phaseResults->find(statement);
    if (found != phaseResults->end())
      return found->second;
  }
  std::cout << "QUERY " << statement << std::endl;
  Capture capture;
  auto result = database.connection->Query(statement, "read");
  const auto log = capture.finish();
  // Preserve the query and diagnostics in the case log for a failing match.
  std::cerr << log;
  if (!result)
    throw std::runtime_error(result.error().ToString() + "\n" + statement);
  Snapshot snapshot;
  std::istringstream lines(log);
  for (std::string line; std::getline(lines, line);) {
    const auto at = line.find(kRewrite);
    if (at != std::string::npos)
      snapshot.indexes.push_back(line.substr(at + std::strlen(kRewrite)));
  }
  const auto& response = result->response();
  for (const auto& name : response.schema().name())
    snapshot.names.push_back(name);
  for (const auto& array : response.arrays())
    snapshot.types.push_back(array.typed_array_case());
  for (size_t row = 0; row < result->length(); ++row) {
    std::string encoded;
    for (const auto& array : response.arrays())
      appendPart(encoded, cell(array, row));
    snapshot.rows.push_back(std::move(encoded));
  }
  for (auto row : *result) {
    if (snapshot.display.size() >= 5)
      break;
    snapshot.display.push_back(row.ToString());
  }
  std::sort(snapshot.rows.begin(), snapshot.rows.end());
  if (phaseResults)
    phaseResults->emplace(statement, snapshot);
  return snapshot;
}

Snapshot materializationOracle(Database& oracle,
                               const bi_verify::EquivalenceCheck& check,
                               OracleResults& phaseResults) {
  auto expected = query(oracle, check.source_query, &phaseResults);
  if (check.zero_carriers_query.empty())
    return expected;
  const auto carriers = query(oracle, check.zero_carriers_query, &phaseResults);
  if (!expected.indexes.empty() || !carriers.indexes.empty())
    throw std::runtime_error(
        "Independent source oracle unexpectedly used an index");
  if (carriers.types.size() != 1 || expected.types.size() != 2 ||
      carriers.types[0] != expected.types[0] ||
      expected.types[1] != neug::Array::kInt64Array)
    throw std::runtime_error(
        "Zero extension requires one carrier key and INT64 COUNT");
  std::unordered_map<std::string, std::string> counts;
  for (const auto& row : expected.rows) {
    const auto colon = row.find(':');
    const auto keyEnd = colon + 1 + std::stoull(row.substr(0, colon));
    if (!counts.emplace(row.substr(0, keyEnd), row.substr(keyEnd)).second)
      throw std::runtime_error("Source aggregate has duplicate carrier keys");
  }
  std::string zero;
  appendPart(
      zero, std::to_string(neug::Array::kInt64Array) + ":V" + bits(int64_t{0}));
  expected.rows.clear();
  expected.display.clear();
  for (const auto& key : carriers.rows) {
    const auto found = counts.find(key);
    expected.rows.push_back(key +
                            (found == counts.end() ? zero : found->second));
    if (found != counts.end())
      counts.erase(found);
  }
  if (!counts.empty())
    throw std::runtime_error("Source aggregate refers to an absent carrier");
  std::sort(expected.rows.begin(), expected.rows.end());
  return expected;
}

bool equivalent(const Snapshot& left, const Snapshot& right,
                bool names = false) {
  return left.rows == right.rows && left.types == right.types &&
         (!names || left.names == right.names);
}

template <class T>
T readBits(const std::string& data) {
  if (data.size() != sizeof(T))
    throw std::runtime_error("Invalid encoded value");
  T value;
  std::memcpy(&value, data.data(), sizeof(T));
  return value;
}

std::string describeRow(const std::string& row) {
  std::ostringstream out;
  out << '[' << std::setprecision(17);
  size_t position = 0;
  bool first = true;
  while (position < row.size()) {
    const auto colon = row.find(':', position);
    const auto length = std::stoull(row.substr(position, colon - position));
    const auto field = row.substr(colon + 1, length);
    position = colon + 1 + length;
    const auto separator = field.find(':');
    const auto type = std::stoi(field.substr(0, separator));
    if (!first)
      out << ", ";
    first = false;
    if (field.at(separator + 1) == 'N') {
      out << "NULL";
      continue;
    }
    const auto value = field.substr(separator + 2);
    switch (type) {
    case neug::Array::kInt32Array:
      out << readBits<int32_t>(value);
      break;
    case neug::Array::kUint32Array:
      out << readBits<uint32_t>(value);
      break;
    case neug::Array::kInt64Array:
    case neug::Array::kTimestampArray:
    case neug::Array::kDateArray:
      out << readBits<int64_t>(value);
      break;
    case neug::Array::kUint64Array:
      out << readBits<uint64_t>(value);
      break;
    case neug::Array::kFloatArray:
      out << readBits<float>(value);
      break;
    case neug::Array::kDoubleArray:
      out << readBits<double>(value);
      break;
    case neug::Array::kBoolArray:
      out << (readBits<bool>(value) ? "true" : "false");
      break;
    default:
      out << std::quoted(value);
      break;
    }
  }
  return out.str() + ']';
}

std::string difference(const Snapshot& actual, const Snapshot& expected) {
  if (equivalent(actual, expected))
    return {};
  std::ostringstream out;
  out << "actual=" << actual.rows.size() << " oracle=" << expected.rows.size();
  if (actual.types != expected.types)
    out << " COLUMN TYPES DIFFER";
  size_t a = 0, b = 0, shown = 0, actualOnly = 0, oracleOnly = 0;
  while (a < actual.rows.size() || b < expected.rows.size()) {
    if (b == expected.rows.size() ||
        (a < actual.rows.size() && actual.rows[a] < expected.rows[b])) {
      ++actualOnly;
      if (shown++ < 8)
        out << "; actual-only " << describeRow(actual.rows[a]);
      ++a;
    } else if (a == actual.rows.size() || expected.rows[b] < actual.rows[a]) {
      ++oracleOnly;
      if (shown++ < 8)
        out << "; oracle-only " << describeRow(expected.rows[b]);
      ++b;
    } else {
      ++a;
      ++b;
    }
  }
  out << "; differing rows " << actualOnly << '/' << oracleOnly;
  return out.str();
}

bool noIndexes(Database& database) {
  // The procedure uses a process-global registry. Inspect this database's own
  // catalog so the independent oracle check cannot read the indexed catalog.
  const auto planner =
      std::dynamic_pointer_cast<neug::GOptPlanner>(database.db->GetPlanner());
  if (!planner || !planner->getClientContext()->getCatalog())
    throw std::runtime_error("Cannot inspect database catalog: " +
                             database.path);
  return planner->getClientContext()
      ->getCatalog()
      ->getExtendedIndexEntries(&neug::Constants::DEFAULT_TRANSACTION)
      .empty();
}

std::vector<Snapshot> verifyState(Report& report, Database& indexed,
                                  Database& oracle,
                                  const bi_verify::BiCase& spec,
                                  const std::string& phase) {
  std::vector<Snapshot> states;
  // Reuse an identical source query only within this unchanged graph state.
  // The cache is destroyed before any DELETE/INSERT or checkpoint/reopen.
  OracleResults phaseResults;
  for (const auto& check : spec.checks) {
    const auto expected = materializationOracle(oracle, check, phaseResults);
    auto actual = query(indexed, check.materialized_query);
    report.add(phase + "/materialization/" + check.label,
               equivalent(actual, expected) && expected.indexes.empty(),
               difference(actual, expected), actual.rows.size());
    states.push_back(std::move(actual));
  }
  for (const auto& check : spec.rewrites) {
    // Fallback eligibility is a schema/shape property. Check it at build and
    // reopen; maintained index values and positive plans are checked after
    // every mutation. This avoids rerunning an expensive unindexed negative
    // workload for each event group while preserving its acceptance checks.
    if (!check.expect_rewrite && phase != "build" && phase != "reopen")
      continue;
    const auto expected = query(oracle, check.query, &phaseResults);
    // Native rewrite evidence is emitted while compiling, not when executing a
    // cached pipeline. A unique comment forces a fresh compilation without
    // changing the query's semantics or output names.
    static size_t compilation = 0;
    const auto actual =
        query(indexed, check.query + "\n// verify compilation " +
                           std::to_string(++compilation));
    const bool hit = !actual.indexes.empty();
    bool selected = false;
    for (const auto& index : actual.indexes)
      for (const auto& marker : check.plan_markers)
        if (lower(index).find(lower(marker)) != std::string::npos)
          selected = true;
    const bool plan = check.expect_rewrite ? hit && selected : !hit;
    std::string detail = difference(actual, expected);
    if (!plan)
      detail += " expected rewrite=" + std::to_string(check.expect_rewrite);
    for (const auto& index : actual.indexes)
      detail += " index=" + index;
    if (actual.names != expected.names)
      detail += " OUTPUT NAMES DIFFER";
    report.add(
        phase + "/rewrite/" + check.label,
        equivalent(actual, expected, true) && plan && expected.indexes.empty(),
        detail, actual.rows.size(), actual.indexes.size());
    // Also execute the unchanged text after every mutation. Its plan is reused
    // across phases, which checks that cached index reads see maintained
    // values.
    const auto cached = query(indexed, check.query);
    report.add(phase + "/cached_query/" + check.label,
               equivalent(cached, expected, true), difference(cached, expected),
               cached.rows.size(), cached.indexes.size());
  }
  return states;
}

std::vector<std::string> parseRow(const std::string& row) {
  // Mutation samples contain only integer IDs and numeric/date/time properties.
  std::vector<std::string> fields;
  std::istringstream input(row);
  for (std::string value; std::getline(input, value, ',');) {
    const auto first = value.find_first_not_of(" \t");
    const auto last = value.find_last_not_of(" \t");
    fields.push_back(first == std::string::npos
                         ? ""
                         : value.substr(first, last - first + 1));
  }
  return fields;
}

inc_test::EdgeSample sample(Database& oracle, const bi_verify::BiCase& spec,
                           const inc_test::EdgeGroup& group, size_t events) {
  inc_test::EdgeSample result(group.variants.size());
  const auto configured = spec.sample_queries.find(group.name);
  if (configured != spec.sample_queries.end() &&
      configured->second.size() != group.variants.size())
    throw std::runtime_error("Sampling query count does not match variants: " +
                             group.name);
  for (size_t i = 0; i < group.variants.size(); ++i) {
    const auto& v = group.variants[i];
    std::string statement =
        "MATCH (a:" + v.source_label + ")-[e:" + v.edge_label +
        "]->(b:" + v.destination_label + ") RETURN a.id, b.id";
    for (const auto& property : v.properties)
      statement += ", e." + property;
    statement += " ORDER BY a.id, b.id";
    if (configured != spec.sample_queries.end() &&
        !configured->second[i].empty())
      statement = configured->second[i];
    statement += " LIMIT " + std::to_string(events);
    std::cout << "SAMPLE " << statement << std::endl;
    auto rows = oracle.connection->Query(statement, "read");
    if (!rows)
      throw std::runtime_error(rows.error().ToString());
    for (auto row : *rows) {
      auto fields = parseRow(row.ToString());
      if (fields.size() == 2) {
        std::string lookup = "MATCH (a:" + v.source_label +
                             " {id:" + std::to_string(std::stoll(fields[0])) +
                             "})-[e:" + v.edge_label +
                             "]->(b:" + v.destination_label +
                             " {id:" + std::to_string(std::stoll(fields[1])) +
                             "}) RETURN a.id, b.id";
        for (const auto& property : v.properties)
          lookup += ", e." + property;
        auto original = oracle.connection->Query(lookup, "read");
        if (!original || original->length() != 1)
          throw std::runtime_error(
              "Sample must identify exactly one physical edge to preserve "
              "its properties: " +
              lookup);
        fields = parseRow((*original->begin()).ToString());
      }
      if (fields.size() != v.properties.size() + 2)
        throw std::runtime_error("Cannot preserve sampled edge properties: " +
                                 row.ToString());
      std::cout << "  EVENT " << group.name << ' ' << v.source_label << "->"
                << v.destination_label;
      for (const auto& field : fields)
        std::cout << ' ' << field;
      std::cout << std::endl;
      result[i].push_back({std::move(fields)});
    }
  }
  return result;
}

std::string edgeQuery(const inc_test::EdgeVariant& v) {
  std::string statement =
      "MATCH (a:" + v.source_label + ")-[e:" + v.edge_label +
      "]->(b:" + v.destination_label + ") RETURN a.id, b.id";
  for (const auto& property : v.properties)
    statement += ", e." + property;
  return statement;
}

void run(Report& report, const bi_verify::BiCase& spec,
         const std::string& indexedPath, const std::string& oraclePath,
         size_t events) {
  // Tests must exercise the default canonical contract regardless of shell env.
  ::unsetenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS");
  Database indexed(indexedPath), oracle(oraclePath);
  report.add("oracle/no_indexes_before_setup", noIndexes(oracle));
  if (!noIndexes(indexed) || !noIndexes(oracle))
    throw std::runtime_error(
        "Source snapshot must contain no indexes; use a clean BI database");
  std::cout << "CASE " << spec.name << " " << spec.notes << std::endl;

  for (const auto& step : spec.setup) {
    const bool reject = step.expectation == bi_verify::Expectation::kReject;
    std::vector<Snapshot> before;
    if (reject) {
      before.push_back(query(indexed, "CALL show_indexes() RETURN *"));
      for (const auto& q : step.unchanged_queries)
        before.push_back(query(indexed, q));
    }
    auto result = indexed.connection->Query(step.query, "update");
    const std::string error = result ? "" : result.error().ToString();
    bool accepted = static_cast<bool>(result);
    if (reject) {
      accepted = !result && !step.error_fragments.empty();
      bool reason = false;
      for (const auto& fragment : step.error_fragments)
        reason =
            reason || lower(error).find(lower(fragment)) != std::string::npos;
      accepted = accepted && reason;
      std::vector<std::string> reads = {"CALL show_indexes() RETURN *"};
      reads.insert(reads.end(), step.unchanged_queries.begin(),
                   step.unchanged_queries.end());
      for (size_t i = 0; i < reads.size(); ++i)
        accepted = equivalent(query(indexed, reads[i]), before[i]) && accepted;
    }
    report.add("setup/" + step.label, accepted,
               (reject ? "expected rejection: " : "") + error);
    if (!accepted)
      throw std::runtime_error("Unexpected setup result: " + step.query);
  }
  indexed.mutator->refresh();
  const auto original = verifyState(report, indexed, oracle, spec, "build");

  for (const auto& group : spec.edge_groups) {
    const auto selected = sample(oracle, spec, group, events);
    const auto count = inc_test::sampleSize(selected);
    report.add(group.name + "/sample", count > 0,
               "bounded source-witness sample per edge variant; all properties "
               "preserved",
               count);
    if (count == 0)
      continue;
    std::vector<Snapshot> originalEdges;
    for (const auto& v : group.variants)
      originalEdges.push_back(query(oracle, edgeQuery(v)));
    const bool removed =
        inc_test::deleteEdges(*indexed.mutator, group, selected) &&
        inc_test::deleteEdges(*oracle.mutator, group, selected);
    report.add(group.name + "/delete", removed, {}, count);
    if (!removed)
      throw std::runtime_error("Failed to apply identical deletes");
    const auto deleted =
        verifyState(report, indexed, oracle, spec, "delete/" + group.name);
    bool changed = false;
    for (size_t i = 0; i < deleted.size(); ++i)
      changed = changed || !equivalent(deleted[i], original[i]);
    report.add(
        group.name + "/effective_update", changed,
        changed
            ? "materialized result changed"
            : "sample missed all materialized witnesses; increase --events");

    const bool restored =
        inc_test::insertEdges(*indexed.mutator, group, selected) &&
        inc_test::insertEdges(*oracle.mutator, group, selected);
    report.add(group.name + "/insert", restored, {}, count);
    if (!restored)
      throw std::runtime_error("Failed to restore identical sampled edges");
    const auto after =
        verifyState(report, indexed, oracle, spec, "restore/" + group.name);
    for (size_t i = 0; i < after.size(); ++i)
      report.add(
          group.name + "/restored_materialization/" + spec.checks[i].label,
          equivalent(after[i], original[i]), difference(after[i], original[i]),
          after[i].rows.size());
    for (size_t i = 0; i < group.variants.size(); ++i) {
      const auto q = edgeQuery(group.variants[i]);
      const auto expected = query(oracle, q), actual = query(indexed, q);
      report.add(group.name + "/restored_base_edges/" + std::to_string(i),
                 equivalent(expected, originalEdges[i]) &&
                     equivalent(actual, expected),
                 difference(actual, originalEdges[i]), actual.rows.size());
    }
  }
  if (!spec.checks.empty()) {
    // Planner registration is nested: close in reverse construction order and
    // fully release both instances before opening their persisted snapshots.
    oracle.close(true);
    indexed.close(true);
    indexed.open();
    oracle.open();
    verifyState(report, indexed, oracle, spec, "reopen");
  }
  report.add("oracle/no_indexes_after_updates", noIndexes(oracle));
}

}  // namespace

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  if (argc == 2 && std::string(argv[1]) == "--list") {
    for (const auto& spec : bi_verify::allCases())
      std::cout << spec.name << '\n';
    return 0;
  }
  if (argc != 6) {
    std::cerr << "Usage: " << argv[0]
              << " INDEX INDEXED_DB ORACLE_DB EVENTS REPORT_JSON\n";
    return 2;
  }
  const bi_verify::BiCase* selected = nullptr;
  for (const auto& spec : bi_verify::allCases())
    if (spec.name == argv[1])
      selected = &spec;
  if (!selected) {
    std::cerr << "Unknown case: " << argv[1] << '\n';
    return 2;
  }
  Report report(argv[1], argv[5]);
  try {
    size_t end = 0;
    const std::string text = argv[4];
    const auto events = std::stoull(text, &end);
    if (end != text.size() || events == 0 || events > 1000000 || text[0] == '-')
      throw std::runtime_error("EVENTS must be between 1 and 1000000");
    if (!std::filesystem::is_directory(argv[2]) ||
        !std::filesystem::is_directory(argv[3]) ||
        std::filesystem::equivalent(argv[2], argv[3]))
      throw std::runtime_error(
          "Two distinct copied database directories are required");
    run(report, *selected, argv[2], argv[3], events);
  } catch (const std::exception& error) {
    report.add("exception", false, error.what());
  }
  report.save(true);
  return report.ok() ? 0 : 1;
}
