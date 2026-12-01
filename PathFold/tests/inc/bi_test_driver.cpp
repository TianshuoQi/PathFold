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
#include "bi_test_driver.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <sstream>
#include <streambuf>
#include <string>
#include <vector>

#include "bi_test_common.h"
#include "glog/logging.h"

namespace bi_test {
namespace {

struct Stats {
  std::vector<double> values;

  void add(double value) { values.push_back(value); }

  double mean() const {
    return values.empty() ? 0.0
                          : std::accumulate(values.begin(), values.end(), 0.0) /
                                values.size();
  }

  double stddev() const {
    if (values.size() < 2)
      return 0.0;
    const double average = mean();
    double sum = 0.0;
    for (double value : values)
      sum += (value - average) * (value - average);
    return std::sqrt(sum / (values.size() - 1));
  }

  std::string format() const {
    std::ostringstream out;
    out << std::fixed << std::setprecision(6) << mean() << " s (sd " << stddev()
        << " s)";
    return out.str();
  }
};

std::string costPercentage(double maintenance_seconds,
                           double fill_execution_seconds) {
  if (fill_execution_seconds <= 0.0)
    return "n/a";
  std::ostringstream out;
  out << std::fixed << std::setprecision(4)
      << maintenance_seconds / fill_execution_seconds * 100.0 << '%';
  return out.str();
}

const IndexSpec* requireSpec(const std::string& index_name) {
  const auto* spec = findIndexSpec(index_name);
  if (spec == nullptr)
    std::cerr << "Unknown BI index configured by test: " << index_name
              << std::endl;
  return spec;
}

class TeeStreamBuf final : public std::streambuf {
 public:
  TeeStreamBuf(std::streambuf* terminal, std::streambuf* log)
      : terminal_(terminal), log_(log) {}

 protected:
  int overflow(int ch) override {
    if (traits_type::eq_int_type(ch, traits_type::eof()))
      return traits_type::not_eof(ch);
    const auto value = traits_type::to_char_type(ch);
    if (traits_type::eq_int_type(terminal_->sputc(value), traits_type::eof()) ||
        traits_type::eq_int_type(log_->sputc(value), traits_type::eof())) {
      return traits_type::eof();
    }
    return ch;
  }

  std::streamsize xsputn(const char* data, std::streamsize size) override {
    const auto terminal_size = terminal_->sputn(data, size);
    const auto log_size = log_->sputn(data, size);
    return std::min(terminal_size, log_size);
  }

  int sync() override {
    return terminal_->pubsync() == 0 && log_->pubsync() == 0 ? 0 : -1;
  }

 private:
  std::streambuf* terminal_;
  std::streambuf* log_;
};

class ScopedBenchmarkLog final {
 public:
  explicit ScopedBenchmarkLog(const std::filesystem::path& path)
      : file_(path, std::ios::out | std::ios::trunc),
        old_out_(std::cout.rdbuf()),
        old_err_(std::cerr.rdbuf()),
        out_tee_(old_out_, file_.rdbuf()),
        err_tee_(old_err_, file_.rdbuf()) {
    if (file_) {
      std::cout.rdbuf(&out_tee_);
      std::cerr.rdbuf(&err_tee_);
    }
  }

  ~ScopedBenchmarkLog() {
    if (file_) {
      std::cout.flush();
      std::cerr.flush();
      std::cout.rdbuf(old_out_);
      std::cerr.rdbuf(old_err_);
    }
  }

  bool good() const { return file_.is_open() && file_.good(); }

 private:
  std::ofstream file_;
  std::streambuf* old_out_;
  std::streambuf* old_err_;
  TeeStreamBuf out_tee_;
  TeeStreamBuf err_tee_;
};

std::string percentageToken(double percentage) {
  std::ostringstream out;
  out << std::fixed << std::setprecision(6) << percentage;
  std::string token = out.str();
  while (!token.empty() && token.back() == '0')
    token.pop_back();
  if (!token.empty() && token.back() == '.')
    token.pop_back();
  return token;
}

std::string scaleFactorToken(const std::filesystem::path& database) {
  std::string path = database.string();
  std::transform(path.begin(), path.end(), path.begin(), [](unsigned char ch) {
    return static_cast<char>(std::tolower(ch));
  });

  std::string scale;
  for (size_t pos = 0; pos + 2 < path.size(); ++pos) {
    if (path[pos] != 's' || path[pos + 1] != 'f' ||
        !std::isdigit(static_cast<unsigned char>(path[pos + 2]))) {
      continue;
    }
    size_t end = pos + 2;
    while (end < path.size() &&
           std::isdigit(static_cast<unsigned char>(path[end]))) {
      ++end;
    }
    scale = "sf" + path.substr(pos + 2, end - (pos + 2));
  }
  return scale.empty() ? "sf_unknown" : scale;
}

std::filesystem::path defaultBenchmarkLogPath(
    const std::string& index_name, const std::filesystem::path& database,
    double percentage) {
  const std::string filename = index_name + "_" + scaleFactorToken(database) +
                               "_" + percentageToken(percentage) + "pct.log";
  return indexTestDirectory(index_name) / filename;
}

bool checkIndexConfiguration(const IndexSpec& spec) {
  if (!validateIndexDefinition(spec))
    return false;
  std::cout << "Index definition: " << indexScriptPath(spec) << std::endl;
  if (spec.name == "bi13") {
    std::cout << "Parameter definition: "
              << indexScriptPath(spec).parent_path() / "parameter.cypher"
              << "\nBI13 endDate: " << bi13EndDate() << std::endl;
  } else if (spec.name == "bi4") {
    std::cout << "FORUM.bi4MaxCountryMemberCount: explicit SET during setup; "
                 "requires rebuild after HASMEMBER/ISLOCATEDIN/ISPARTOF "
                 "changes, excluded from automatic FILL maintenance timing."
              << std::endl;
  }
  return true;
}

}  // namespace

int runCorrectness(const std::string& index_name, int argc, char* argv[]) {
  google::InitGoogleLogging(argv[0]);
  const auto* spec = requireSpec(index_name);
  if (argc == 2 && std::string(argv[1]) == "--check-scripts")
    return spec && checkIndexConfiguration(*spec) ? 0 : 2;
  const std::filesystem::path source =
      // Default $PATHFOLD_DATA_DIR/bi_sf1; the driver writes to it, so pass a copy.
      argc > 1 ? std::filesystem::path(argv[1])
      : std::getenv("PATHFOLD_DATA_DIR") != nullptr
          ? std::filesystem::path(std::getenv("PATHFOLD_DATA_DIR")) / "bi_sf1"
          : std::filesystem::path();
  const double percentage = argc > 2 ? std::atof(argv[2]) : 10.0;

  if (spec == nullptr || argc > 3 || !std::isfinite(percentage) ||
      percentage <= 0.0 || percentage > 100.0) {
    std::cerr << "Usage: " << argv[0] << " [SF1_DB] [PCT] | --check-scripts"
              << std::endl;
    return 2;
  }
  if (!checkIndexConfiguration(*spec))
    return 2;
  if (!std::filesystem::is_directory(source)) {
    std::cerr << "Database directory does not exist: " << source << std::endl;
    return 2;
  }

  std::cout << "Using caller-provided SF1 working copy: " << source
            << std::endl;
  neug::NeugDB db;
  db.Open(source.string(), 4, neug::DBMode::READ_WRITE, "gopt", false, true,
          false, false);
  auto connection = db.Connect();
  DirectMutator mutator(db);

  bool all_ok = cleanupIndex(db, *connection);
  int checks = 0;
  int failures = 0;

  std::cout
      << "\n============================================================\n"
      << spec->name << " correctness (full materialization snapshot)"
      << std::endl;
  for (size_t group_index = 0; group_index < spec->edge_groups.size();
       ++group_index) {
    if (!all_ok && checks == 0)
      break;
    const auto& group = spec->edge_groups[group_index];
    std::cout << "\n  Mutation: " << group.name << "\n    FILL target(s): ";
    for (size_t target = 0; target < group.fill_targets.size(); ++target) {
      if (target != 0)
        std::cout << ", ";
      std::cout << group.fill_targets[target];
    }
    std::cout << std::endl;
    if (group.fill_targets.empty()) {
      std::cerr << "  No relevant FILL target configured" << std::endl;
      all_ok = false;
      continue;
    }
    bool ok = cleanupIndex(db, *connection, spec);

    bool sample_ok = false;
    auto sample = sampleEdges(*connection, group, percentage,
                              42U + static_cast<uint32_t>(group_index * 104729),
                              sample_ok);
    ok = sample_ok && sampleSize(sample) > 0 && ok;
    if (sampleSize(sample) == 0)
      std::cerr << "  No base edges sampled for " << group.name << std::endl;

    // Path A: build first, then exercise incremental DELETE maintenance.
    if (!ok || !setupIndex(*connection, *spec)) {
      std::cerr << "  Setup/sample failed before mutations" << std::endl;
      all_ok = false;
      break;
    }
    mutator.refresh();
    bool snap_ok = false;
    const auto original = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    ok = deleteEdges(mutator, group, sample) && ok;
    const auto incremental = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;

    // Restore path A and verify incremental INSERT maintenance.
    ok = insertEdges(mutator, group, sample) && ok;
    const auto restored = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    ok = compareSnapshots(restored, original,
                          "incremental INSERT restores original") &&
         ok;

    // Path B runs next on the same restored working copy: apply identical
    // DELETEs first, then rebuild from scratch for the full comparison.
    if (!cleanupIndex(db, *connection, spec)) {
      all_ok = false;
      break;
    }
    mutator.refresh();
    ok = deleteEdges(mutator, group, sample) && ok;
    ok = setupIndex(*connection, *spec) && ok;
    mutator.refresh();
    const auto rebuilt = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    ok = compareSnapshots(incremental, rebuilt,
                          "incremental DELETE == fresh FILL") &&
         ok;
    ok = insertEdges(mutator, group, sample) && ok;
    const auto rebuilt_restored = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok &&
         compareSnapshots(rebuilt_restored, original,
                          "fresh FILL + INSERT restores original") &&
         ok;

    ++checks;
    if (!ok) {
      ++failures;
      all_ok = false;
      std::cout << "  RESULT: FAIL" << std::endl;
    } else {
      std::cout << "  RESULT: PASS" << std::endl;
    }
    all_ok = cleanupIndex(db, *connection, spec) && all_ok;
  }

  cleanupIndex(db, *connection);
  connection->Close();
  connection.reset();
  // DirectMutator (and its storage allocator) is still alive here.
  db.Close();

  std::cout << "\nCorrectness summary for " << spec->name << ": "
            << checks - failures << '/' << checks << " mutation groups passed"
            << std::endl;
  return all_ok ? 0 : 1;
}

int runBenchmark(const std::string& index_name, int argc, char* argv[]) {
  google::InitGoogleLogging(argv[0]);
  const auto* spec = requireSpec(index_name);
  if (argc == 2 && std::string(argv[1]) == "--check-scripts")
    return spec && checkIndexConfiguration(*spec) ? 0 : 2;
  const std::filesystem::path source =
      // Default $PATHFOLD_DATA_DIR/bi_sf10; the driver writes to it, so pass a copy.
      argc > 1 ? std::filesystem::path(argv[1])
      : std::getenv("PATHFOLD_DATA_DIR") != nullptr
          ? std::filesystem::path(std::getenv("PATHFOLD_DATA_DIR")) / "bi_sf10"
          : std::filesystem::path();
  const double percentage = argc > 2 ? std::atof(argv[2]) : 1.0;
  // Four total rounds by default: one warmup followed by three measurements.
  const int rounds = argc > 3 ? std::atoi(argv[3]) : 4;

  if (spec == nullptr || argc > 5 || !std::isfinite(percentage) ||
      percentage <= 0.0 || percentage > 100.0 || rounds < 2) {
    std::cerr << "Usage: " << argv[0]
              << " [SF10_DB] [PCT] [ROUNDS>=2] [LOG_FILE] | --check-scripts\n"
                 "Round 1 is warmup. SF10_DB must be a writable working copy."
              << std::endl;
    return 2;
  }
  if (!std::filesystem::is_directory(source)) {
    std::cerr << "Database directory does not exist: " << source << std::endl;
    return 2;
  }

  const std::filesystem::path log_path =
      argc > 4 ? argv[4]
               : defaultBenchmarkLogPath(index_name, source, percentage);
  std::error_code directory_error;
  if (!log_path.parent_path().empty()) {
    std::filesystem::create_directories(log_path.parent_path(),
                                        directory_error);
  }
  if (directory_error) {
    std::cerr << "Cannot create benchmark log directory: "
              << log_path.parent_path() << ": " << directory_error.message()
              << std::endl;
    return 2;
  }
  ScopedBenchmarkLog benchmark_log(log_path);
  if (!benchmark_log.good()) {
    std::cerr << "Cannot open benchmark log: " << log_path << std::endl;
    return 2;
  }
  if (!checkIndexConfiguration(*spec))
    return 2;

  std::cout << "Using caller-provided SF10 working copy: " << source << '\n'
            << "Benchmark log: " << log_path << std::endl;

  neug::NeugDB db;
  db.Open(source.string(), 24, neug::DBMode::READ_WRITE, "gopt", false, true,
          false, false);
  auto connection = db.Connect();
  DirectMutator mutator(db);
  bool all_ok = cleanupIndex(db, *connection);

  std::cout
      << "\n============================================================\n"
      << spec->name << " maintenance benchmark" << std::endl;
  for (size_t group_index = 0; group_index < spec->edge_groups.size();
       ++group_index) {
    if (!all_ok)
      break;
    const auto& group = spec->edge_groups[group_index];
    std::cout << "\n  Mutation: " << group.name << "\n    FILL target(s): ";
    for (size_t target = 0; target < group.fill_targets.size(); ++target) {
      if (target != 0)
        std::cout << ", ";
      std::cout << group.fill_targets[target];
    }
    std::cout << std::endl;
    if (group.fill_targets.empty()) {
      std::cerr << "  No relevant FILL target configured" << std::endl;
      all_ok = false;
      continue;
    }
    bool sample_ok = false;
    const auto sample = sampleEdges(
        *connection, group, percentage,
        42U + static_cast<uint32_t>(group_index * 104729), sample_ok);
    const int64_t events = sampleSize(sample);
    if (!sample_ok || events == 0) {
      std::cerr << "  Cannot benchmark an empty/invalid sample" << std::endl;
      all_ok = false;
      continue;
    }

    const size_t target_count = group.fill_targets.size();
    std::vector<Stats> hot_fill_execution_stats(target_count);
    std::vector<Stats> delete_maintenance_stats(target_count);
    std::vector<Stats> insert_maintenance_stats(target_count);
    bool setup_ok = cleanupIndex(db, *connection, spec);
    std::vector<double> fill_execution_seconds;
    setup_ok = setup_ok &&
               setupIndexForBenchmark(*connection, *spec, group.fill_targets,
                                      fill_execution_seconds);
    mutator.refresh();
    if (!setup_ok) {
      std::cerr << "    setup failed; stopping this mutation group"
                << std::endl;
      all_ok = false;
      continue;
    }
    for (int round = 1; round <= rounds; ++round) {
      const bool warmup = round == 1;
      std::cout << "    round " << round << (warmup ? " (warmup)" : "")
                << std::endl;
      bool round_ok = true;

      db.getFillIndexRegistry().ResetMaintenanceTiming();
      const bool delete_ok = deleteEdges(mutator, group, sample);
      std::vector<neug::FillMaintenanceTiming> delete_timing;
      delete_timing.reserve(target_count);
      for (const auto& target : group.fill_targets) {
        delete_timing.push_back(
            db.getFillIndexRegistry().GetMaintenanceTiming(target));
      }
      round_ok = delete_ok && round_ok;

      db.getFillIndexRegistry().ResetMaintenanceTiming();
      const bool insert_ok = insertEdges(mutator, group, sample);
      std::vector<neug::FillMaintenanceTiming> insert_timing;
      insert_timing.reserve(target_count);
      for (const auto& target : group.fill_targets) {
        insert_timing.push_back(
            db.getFillIndexRegistry().GetMaintenanceTiming(target));
      }
      round_ok = insert_ok && round_ok;

      if (!round_ok) {
        std::cerr << "    round failed; stopping this mutation group"
                  << std::endl;
        all_ok = false;
        break;
      }
      if (!warmup) {
        for (size_t target = 0; target < target_count; ++target) {
          hot_fill_execution_stats[target].add(fill_execution_seconds[target]);
          delete_maintenance_stats[target].add(delete_timing[target].delete_ns /
                                               1e9);
          insert_maintenance_stats[target].add(insert_timing[target].insert_ns /
                                               1e9);
        }
      }
      for (size_t target = 0; target < target_count; ++target) {
        const double delete_maintenance = delete_timing[target].delete_ns / 1e9;
        const double insert_maintenance = insert_timing[target].insert_ns / 1e9;
        std::cout << "        " << group.fill_targets[target]
                  << ": FILL internal execution="
                  << fill_execution_seconds[target]
                  << " s, DELETE maint=" << delete_maintenance
                  << " s / maint-to-FILL-internal="
                  << costPercentage(delete_maintenance,
                                    fill_execution_seconds[target])
                  << ", INSERT maint=" << insert_maintenance
                  << " s / maint-to-FILL-internal="
                  << costPercentage(insert_maintenance,
                                    fill_execution_seconds[target])
                  << std::endl;
      }
    }

    for (size_t target = 0; target < target_count; ++target) {
      if (hot_fill_execution_stats[target].values.empty())
        continue;
      std::cout << "  SUMMARY " << spec->name << '/' << group.name << " ("
                << events << " base edges per round, "
                << hot_fill_execution_stats[target].values.size()
                << " measured rounds)\n"
                << "    FILL target:       " << group.fill_targets[target]
                << '\n'
                << "    Hot FILL internal execution: "
                << hot_fill_execution_stats[target].format() << '\n'
                << "    DELETE maintenance:"
                << delete_maintenance_stats[target].format() << '\n'
                << "    DELETE maintenance / hot FILL internal execution: "
                << costPercentage(delete_maintenance_stats[target].mean(),
                                  hot_fill_execution_stats[target].mean())
                << '\n'
                << "    INSERT maintenance:"
                << insert_maintenance_stats[target].format() << '\n'
                << "    INSERT maintenance / hot FILL internal execution: "
                << costPercentage(insert_maintenance_stats[target].mean(),
                                  hot_fill_execution_stats[target].mean())
                << std::endl;
    }
    cleanupIndex(db, *connection, spec);
  }

  cleanupIndex(db, *connection);
  connection->Close();
  connection.reset();
  // DirectMutator (and its storage allocator) is still alive here.
  db.Close();
  return all_ok ? 0 : 1;
}

}  // namespace bi_test
