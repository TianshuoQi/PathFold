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
#include "framework/test_driver.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <numeric>
#include <map>
#include <stdexcept>
#include <sstream>
#include <streambuf>
#include <string>
#include <vector>

#include "framework/workloads/bi/validation.h"
#include "framework/workloads/ic/validation.h"
#include "framework/workloads/finbench/validation.h"
#include "framework/test_common.h"
#include "glog/logging.h"
#include "neug/fill/config.h"

namespace inc_test {
namespace {

// Exp-4 soundness options (unset = previous behaviour).
int incThreads(int fallback) {
  if (const char* value = std::getenv("NEUG_INC_THREADS")) {
    const int threads = std::atoi(value);
    if (threads > 0) return threads;
  }
  return fallback;
}

// NEUG_INC_SEED_BY_NAME=1: seed each update group by its name (FNV-1a), so the
// same edge table draws the same sample whatever its position in the spec.
uint32_t sampleSeed(const EdgeGroup& group, size_t group_index) {
  if (std::getenv("NEUG_INC_SEED_BY_NAME") == nullptr)
    return 42U + static_cast<uint32_t>(group_index * 104729);
  uint32_t hash = 2166136261U;
  for (unsigned char c : group.name) { hash ^= c; hash *= 16777619U; }
  return 42U + (hash & 0x7fffffffU);
}

int fillRepeats() {
  if (const char* value = std::getenv("NEUG_INC_FILL_REPEATS")) {
    const int repeats = std::atoi(value);
    if (repeats > 0) return repeats;
  }
  return 1;
}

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

double maintenanceSeconds(const neug::FillMaintenanceTiming& timing,
                          bool insert) {
  // Source-query refreshes execute after notification callbacks. Include
  // their separately recorded cost in the operation that triggered them.
  return ((insert ? timing.insert_ns : timing.delete_ns) +
          timing.source_refresh_ns) / 1e9;
}

const IndexSpec* requireSpec(const std::string& index_name) {
  const auto* spec = findIndexSpec(index_name);
  if (spec == nullptr)
    std::cerr << "Unknown index configured by test: " << index_name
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
  std::string workload = "bi";
  for (const auto* candidate : {"ic", "lsqb", "finbench", "hetionet"}) {
    if (index_name.rfind(std::string(candidate) + '_', 0) == 0) {
      workload = candidate;
      break;
    }
  }
  return std::filesystem::path(INC_TEST_ROOT) / "benchmark_results" / workload /
         "raw" / index_name / filename;
}

bool alignedExp1(const IndexSpec& spec) {
  return spec.name == "bi4" || spec.name == "bi4c" || spec.name == "bi6" || spec.name == "bi13" ||
         spec.name == "bi14a" || spec.name == "ic_ic5" || spec.name == "ic_ic14" ||
         spec.name.starts_with("finbench_");
}

bool validateIndependentCounts(neug::NeugDB& db, const IndexSpec& spec,
                               const std::string& stage) {
  return bi::validateIndependentCounts(db, spec, stage) &&
         ic::validateIndependentCounts(db, spec, stage) &&
         finbench::validateAggregates(db, spec, stage);
}

bool compareIndexSnapshots(const IndexSpec& spec,
                          const std::vector<std::string>& left,
                          const std::vector<std::string>& right,
                          const std::string& stage) {
  if (spec.name.starts_with("finbench_"))
    return finbench::compareAggregateSnapshots(left, right, stage);
  return compareSnapshots(left, right, stage);
}

bool logMaintenancePath(neug::NeugDB& db, const IndexSpec& spec,
                        const EdgeGroup& group, bool insert, int64_t events) {
  const bool profile_writeback = std::getenv("NEUG_INC_WRITEBACK_PROFILE") != nullptr;
  const bool strict_path_check =
      alignedExp1(spec) || spec.name.starts_with("hetionet_");
  if (!strict_path_check && !spec.name.starts_with("bi")) {
    return true;
  }
  bool ok = true;
  for (const auto& target : group.fill_targets) {
    const auto t = db.getFillIndexRegistry().GetMaintenanceTiming(target);
    // BI4 reaches ROOT_POST through its shared BI3 index. Its native derived
    // edge updater reports callbacks but no anchored-path category.
    const bool shared_root_post =
        (spec.name == "bi4" || spec.name == "bi4c") && target == "ROOT_POST()";
    const bool transitive_bi4 =
        (spec.name == "bi4" || spec.name == "bi4c") && group.name.starts_with("REPLYOF_COMMENT_") &&
        target == "BI4_MESSAGE_COUNT()";
    const auto callbacks = insert ? t.insert_events : t.delete_events;
    const auto paths =
        t.anchored_degree_batches + t.anchored_aggregate_batches +
        t.anchored_derivation_batches + t.legacy_batches +
        t.affected_anchor_recompute_batches + t.target_edge_initialize_batches +
        t.target_edge_remove_batches + t.source_refreshes +
        t.factorized_two_hop_batches;
    std::cout << "PATH target=" << target << " mutation=" << group.name
              << " operation=" << (insert ? "INSERT" : "DELETE")
              << " events=" << events << " callbacks=" << callbacks
              << " callback_seconds="
              << (insert ? t.insert_ns : t.delete_ns) / 1e9
              << " anchored_degree=" << t.anchored_degree_batches
              << " factorized_two_hop=" << t.factorized_two_hop_batches
              << " carrier_count_delta=" << t.carrier_count_delta_batches
              << " carrier_count_recompute=" << t.carrier_count_recompute_batches
              << " recursive_distinct=" << t.recursive_distinct_batches
              << " unique_walk=" << t.unique_walk_batches
              << " endpoint_pair=" << t.endpoint_pair_batches
              << " anchored_aggregate=" << t.anchored_aggregate_batches
              << " anchored_derivation=" << t.anchored_derivation_batches
              << " legacy=" << t.legacy_batches << " affected_anchor_recompute="
              << t.affected_anchor_recompute_batches
              << " target_edge_initialize=" << t.target_edge_initialize_batches
              << " target_edge_remove=" << t.target_edge_remove_batches
              << " input_edges=" << t.path_input_edges
              << " output_rows=" << t.path_output_rows
              << " source_refreshes=" << t.source_refreshes
              << " source_full=" << t.source_full_refreshes
              << " source_keys=" << t.source_keys_evaluated
              << " source_rows=" << t.source_rows_evaluated
              << " source_seconds=" << t.source_refresh_ns / 1e9;
    if (profile_writeback) {
      const auto inclusive_ns = (insert ? t.insert_ns : t.delete_ns) +
                                t.source_refresh_ns;
      const auto writeback_ns = (insert ? t.insert_writeback_ns
                                        : t.delete_writeback_ns) +
                                t.source_refresh_writeback_ns;
      const bool covered = t.writeback_complete && writeback_ns >= 0 &&
                           writeback_ns <= inclusive_ns;
      std::cout << " writeback_seconds=" << writeback_ns / 1e9
                << " compute_seconds=" << (inclusive_ns - writeback_ns) / 1e9
                << " coverage=" << covered;
      ok = covered && ok;
    }
    std::cout << std::endl;
    if (shared_root_post) {
      const auto nested =
          db.getFillIndexRegistry().GetMaintenanceTiming("BI4_MESSAGE_COUNT()");
      std::cout << "TRANSITIVE_PATH target=BI4_MESSAGE_COUNT() mutation="
                << group.name << " operation=" << (insert ? "INSERT" : "DELETE")
                << " callbacks=" << (insert ? nested.insert_events : nested.delete_events)
                << " callback_seconds="
                << (insert ? nested.insert_ns : nested.delete_ns) / 1e9
                << " writeback_seconds="
                << (insert ? nested.insert_writeback_ns : nested.delete_writeback_ns) / 1e9
                << std::endl;
    }
    if (callbacks == 0 ||
        (strict_path_check && !shared_root_post && !transitive_bi4 &&
         (paths == 0 ||
          (t.source_refreshes == 0 && t.path_input_edges < events))))
      ok = false;
  }
  return ok;
}

}  // namespace

int runCorrectness(const std::string& index_name, int argc, char* argv[]) {
  google::InitGoogleLogging(argv[0]);
  const auto* spec = requireSpec(index_name);
  // Default $PATHFOLD_DATA_DIR/<db>; the driver writes to it, so pass a copy.
  const char* data_dir = std::getenv("PATHFOLD_DATA_DIR");
  const std::filesystem::path source =
      argc > 1 ? std::filesystem::path(argv[1])
      : data_dir == nullptr ? std::filesystem::path()
      : std::filesystem::path(data_dir) /
            (index_name.starts_with("ic_")         ? "ic_sf0.1"
             : index_name.starts_with("finbench_") ? "finbench_sf1"
                                                   : "bi_sf1");
  const double percentage = argc > 2 ? std::atof(argv[2]) : 10.0;

  if (spec == nullptr || argc > 3 || percentage <= 0.0 || percentage > 100.0) {
    std::cerr << "Usage: " << argv[0] << " [SF1_DB] [PCT]" << std::endl;
    return 2;
  }
  if (!std::filesystem::is_directory(source)) {
    std::cerr << "Database directory does not exist: " << source << std::endl;
    return 2;
  }

  std::cout << "Using working copy: " << source
            << std::endl;
  neug::NeugDB db;
  db.Open(source.string(), incThreads(4), neug::DBMode::READ_WRITE, "gopt", false, true,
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
  for (const size_t group_index : selectedEdgeGroups(*spec)) {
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
    auto sample = sampleEdges(db, *connection, group, percentage,
                              sampleSeed(spec->edge_groups[group_index], group_index),
                              sample_ok);
    ok = sample_ok && sampleSize(sample) > 0 && ok;
    if (sampleSize(sample) == 0)
      std::cerr << "  No base edges sampled for " << group.name << std::endl;

    const auto baseBefore =
        alignedExp1(*spec) ? baseEdgeFingerprint(db, group) : "";
    // Path A: build first, then exercise incremental DELETE maintenance.
    ok = setupIndex(*connection, *spec) && ok;
    mutator.refresh();
    if (!ok ||
        (alignedExp1(*spec) && !validateMaintenanceSubscriptions(db, group))) {
      ++checks;
      ++failures;
      all_ok = false;
      std::cout << "  RESULT: FAIL (setup/subscription)" << std::endl;
      continue;
    }
    ok = validateIndependentCounts(db, *spec, "initial-FILL") && ok;
    bool snap_ok = false;
    const auto original = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    db.getFillIndexRegistry().ResetMaintenanceTiming();
    ok = deleteEdges(mutator, group, sample) && ok;
    ok = logMaintenancePath(db, *spec, group, false, sampleSize(sample)) && ok;
    ok = validateIndependentCounts(db, *spec, "after-DELETE") && ok;
    const auto incremental = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;

    // Restore path A and verify incremental INSERT maintenance.
    db.getFillIndexRegistry().ResetMaintenanceTiming();
    ok = insertEdges(mutator, group, sample) && ok;
    ok = logMaintenancePath(db, *spec, group, true, sampleSize(sample)) && ok;
    ok = validateIndependentCounts(db, *spec, "after-INSERT") && ok;
    if (alignedExp1(*spec))
      ok = (baseEdgeFingerprint(db, group) == baseBefore) && ok;
    const auto restored = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    ok = compareIndexSnapshots(*spec, restored, original,
                          "incremental INSERT restores original") &&
         ok;

    // Path B runs next on the same restored working copy: apply identical
    // DELETEs first, then rebuild from scratch for the full comparison.
    ok = cleanupIndex(db, *connection, spec) && ok;
    mutator.refresh();
    ok = deleteEdges(mutator, group, sample) && ok;
    ok = setupIndex(*connection, *spec) && ok;
    mutator.refresh();
    ok = validateIndependentCounts(db, *spec, "fresh-FILL-after-DELETE") &&
         ok;
    const auto rebuilt = snapshot(*connection, *spec, snap_ok);
    ok = snap_ok && ok;
    ok = compareIndexSnapshots(*spec, incremental, rebuilt,
                          "incremental DELETE == fresh FILL") &&
         ok;
    ok = insertEdges(mutator, group, sample) && ok;
    ok = validateIndependentCounts(db, *spec, "path-B-restored") && ok;
    if (alignedExp1(*spec)) {
      const bool same = baseEdgeFingerprint(db, group) == baseBefore;
      std::cout << "BASE_RESTORED " << group.name << " equal=" << same
                << std::endl;
      ok = same && ok;
    }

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
  std::cout << std::setprecision(12);
  const bool check_correctness = std::getenv("NEUG_INC_SKIP_CORRECTNESS") == nullptr;
  const auto* spec = requireSpec(index_name);
  // Default $PATHFOLD_DATA_DIR/<db>; the driver writes to it, so pass a copy.
  const char* data_dir = std::getenv("PATHFOLD_DATA_DIR");
  const std::filesystem::path source =
      argc > 1 ? std::filesystem::path(argv[1])
      : data_dir == nullptr ? std::filesystem::path()
      : std::filesystem::path(data_dir) /
            (index_name.starts_with("ic_")         ? "ic_sf10"
             : index_name.starts_with("finbench_") ? "finbench_sf10"
                                                   : "bi_sf10");
  const std::string percentage_argument = argc > 2 ? argv[2] : "1";
  const int rounds = argc > 3 ? std::atoi(argv[3]) : 4;
  std::vector<double> percentages;
  try {
    if (percentage_argument.empty() || percentage_argument.back() == ',')
      throw std::invalid_argument("empty percentage");
    std::istringstream input(percentage_argument);
    std::string token;
    while (std::getline(input, token, ',')) {
      size_t consumed = 0;
      const auto value = std::stod(token, &consumed);
      if (consumed != token.size() || !std::isfinite(value) || value <= 0 || value > 100 ||
          std::find(percentages.begin(), percentages.end(), value) != percentages.end())
        throw std::invalid_argument("invalid or repeated percentage");
      percentages.push_back(value);
    }
  } catch (const std::exception& error) {
    std::cerr << "Invalid percentage list: " << error.what() << std::endl;
    return 2;
  }
  if (!spec || argc > 5 || percentages.empty() || rounds < 2 || !std::filesystem::is_directory(source)) {
    std::cerr << "Usage: " << argv[0]
              << " [DATABASE] [PCT[,PCT...]] [ROUNDS>=2] [LOG_FILE_OR_DIRECTORY]" << std::endl;
    return 2;
  }
  const bool session_mode = percentages.size() > 1 || std::getenv("NEUG_INC_SESSION") != nullptr;
  const auto groups = selectedEdgeGroups(*spec);
  if (groups.empty()) return 2;
  int benchmark_threads = incThreads(24);
  if (const char* configured = std::getenv("NEUG_INC_BENCHMARK_THREADS")) {
    try {
      size_t consumed = 0;
      benchmark_threads = std::stoi(configured, &consumed);
      if (consumed != std::string(configured).size() || benchmark_threads < 1)
        throw std::invalid_argument("invalid benchmark thread count");
    } catch (const std::exception&) {
      std::cerr << "Invalid NEUG_INC_BENCHMARK_THREADS" << std::endl;
      return 2;
    }
  }
  neug::NeugDB db;
  if (!db.Open(source.string(), benchmark_threads, neug::DBMode::READ_WRITE, "gopt", false, true, false, false)) return 1;
  std::cout << "BENCHMARK_THREADS engine=" << benchmark_threads << " maintenance_cap="
            << (neug::fill::env(neug::fill::Flag::FillMaintenanceMaxThreads)
                    ? neug::fill::env(neug::fill::Flag::FillMaintenanceMaxThreads)
                    : "none")
            << " fill_repeats=" << fillRepeats() << std::endl;
  std::cout << "BENCHMARK_DB_OPEN index=" << index_name << " percentages=" << percentage_argument
            << " opens=1 threads=" << benchmark_threads << std::endl;
  auto connection = db.Connect();
  DirectMutator mutator(db);
  bool all_ok = cleanupIndex(db, *connection);
  struct MasterSample { EdgeSample rows; std::vector<size_t> populations; std::string fingerprint; };
  std::map<size_t, MasterSample> masters;
  std::map<std::string, double> session_fill_baselines;
  const bool profile_writeback = std::getenv("NEUG_INC_WRITEBACK_PROFILE") != nullptr;
  bool session_indexes_ready = false;
  if (session_mode && all_ok) {
    const auto maximum = *std::max_element(percentages.begin(), percentages.end());
    for (auto group_index : groups) {
      auto& master = masters[group_index];
      bool ok = false;
      master.rows = sampleEdges(db, *connection, spec->edge_groups[group_index], maximum,
          sampleSeed(spec->edge_groups[group_index], group_index), ok, &master.populations);
      master.fingerprint = baseEdgeFingerprint(db, spec->edge_groups[group_index]);
      all_ok = ok && sampleSize(master.rows) > 0 && all_ok;
      std::cout << "SAMPLE_MASTER group=" << spec->edge_groups[group_index].name
                << " maximum_percentage=" << maximum << " events=" << sampleSize(master.rows)
                << " seed=" << sampleSeed(spec->edge_groups[group_index], group_index) << std::endl;
    }
  }
  for (const auto percentage : percentages) {
    if (!all_ok) break;
    const auto log_path = argc > 4
        ? (percentages.size() == 1 ? std::filesystem::path(argv[4])
           : std::filesystem::path(argv[4]) / percentageToken(percentage) /
                 (index_name + "_" + percentageToken(percentage) + "pct.log"))
        : defaultBenchmarkLogPath(index_name, source, percentage);
    std::error_code error;
    if (!log_path.parent_path().empty()) std::filesystem::create_directories(log_path.parent_path(), error);
    if (error) { all_ok = false; break; }
    ScopedBenchmarkLog benchmark_log(log_path);
    if (!benchmark_log.good()) { all_ok = false; break; }
    bool point_ok = true;
    std::cout << "Using caller-provided " << scaleFactorToken(source) << " working copy: " << source
              << "\nBenchmark log: " << log_path
              << "\nBENCHMARK_POINT_BEGIN index=" << index_name << " percentage=" << percentage
              << " database_session=1" << std::endl;
    std::cout
        << "\n============================================================\n"
        << spec->name << " maintenance benchmark" << std::endl;
    if (session_mode && !session_indexes_ready) {
      std::vector<std::string> targets;
      for (const auto group_index : groups) {
        for (const auto& target : spec->edge_groups[group_index].fill_targets) {
          if (std::find(targets.begin(), targets.end(), target) == targets.end())
            targets.push_back(target);
        }
      }
      std::cout << "BENCHMARK_INDEX_SETUP_BEGIN index=" << index_name
                << " scope=query_session_before_updates targets=" << targets.size() << std::endl;
      std::vector<double> seconds;
      std::vector<double> writeback_seconds;
      // Build the index fill_repeats times (drop + FILL each time) and use the mean
      // of the timed FILL statements; the last build is the one that is maintained.
      const int fill_repeats = fillRepeats();
      bool ready = true;
      seconds.assign(targets.size(), 0.0);
      writeback_seconds.assign(targets.size(), 0.0);
      for (int run = 1; run <= fill_repeats && ready; ++run) {
        std::vector<double> run_seconds, run_writeback;
        ready = cleanupIndex(db, *connection, spec);
        if (ready)
          ready = setupIndexForBenchmark(*connection, *spec, targets, run_seconds,
                                        profile_writeback ? &run_writeback : nullptr);
        for (size_t i = 0; ready && i < targets.size(); ++i) {
          seconds[i] += run_seconds[i] / fill_repeats;
          std::cout << "SESSION_FILL_RUN target=" << targets[i] << " run=" << run
                    << " seconds=" << run_seconds[i];
          if (profile_writeback) {
            writeback_seconds[i] += run_writeback[i] / fill_repeats;
            const auto exclusive = run_seconds[i] - run_writeback[i];
            std::cout << " writeback_seconds=" << run_writeback[i]
                      << " compute_seconds=" << exclusive;
            ready = run_writeback[i] >= 0 && exclusive > 0 && ready;
          }
          std::cout << std::endl;
        }
      }
      if (ready) {
        mutator.refresh();
        for (const auto group_index : groups)
        {
          const auto& checked = spec->edge_groups[group_index];
          if (spec->name == "bi4m" && checked.name.starts_with("REPLYOF")) {
            // BI4_MESSAGE_COUNT reads ROOT_POST, so a REPLYOF change reaches it
            // through ROOT_POST maintenance: check that subscription instead.
            auto via = checked;
            via.fill_targets = {"ROOT_POST()"};
            ready = validateMaintenanceSubscriptions(db, via, true) && ready;
          } else {
            ready = validateMaintenanceSubscriptions(db, checked, spec->name != "bi5") && ready;
          }
        }
      }
      if (ready) {
        for (size_t i = 0; i < targets.size(); ++i) {
          session_fill_baselines.emplace(targets[i], seconds[i]);
          std::cout << "SESSION_FILL_BASELINE target=" << targets[i]
                    << " samples=" << fillRepeats() << " seconds=" << seconds[i];
          if (profile_writeback) {
            const auto exclusive = seconds[i] - writeback_seconds[i];
            const bool covered = writeback_seconds[i] >= 0 && exclusive > 0;
            std::cout << " writeback_seconds=" << writeback_seconds[i]
                      << " compute_seconds=" << exclusive
                      << " coverage=" << covered;
            ready = covered && ready;
          }
          std::cout << std::endl;
        }
      }
      std::cout << "BENCHMARK_INDEX_SETUP_END index=" << index_name
                << " ok=" << ready << " targets=" << targets.size() << std::endl;
      if (!ready) {
        all_ok = false;
        break;
      }
      session_indexes_ready = true;
    }
    const bool check_restoration =
        alignedExp1(*spec) || spec->name == "bi3" || spec->name == "bi5" ||
        spec->name == "bi9";
    for (const size_t group_index : selectedEdgeGroups(*spec)) {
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
        point_ok = false;
        continue;
      }
      bool sample_ok = true;
      EdgeSample individual;
      std::vector<size_t> prefix_counts;
      const EdgeSample* selected = nullptr;
      if (session_mode) {
        const auto& master = masters.at(group_index);
        selected = &master.rows;
        for (size_t variant = 0; variant < master.populations.size(); ++variant) {
          const auto population = master.populations[variant];
          const auto count = population == 0 ? 0 : std::min(population,
              std::max<size_t>(1, static_cast<size_t>(population * percentage / 100.0)));
          prefix_counts.push_back(count);
          sample_ok = count <= master.rows[variant].size() && sample_ok;
          std::cout << "SAMPLE_PREFIX group=" << group.name << " variant=" << variant
                    << " percentage=" << percentage << " population=" << population
                    << " selected=" << count << " original_population=1" << std::endl;
        }
      } else {
        individual = sampleEdges(db, *connection, group, percentage,
            sampleSeed(spec->edge_groups[group_index], group_index), sample_ok);
        selected = &individual;
      }
      const auto& sample = *selected;
      const auto* prefix = session_mode ? &prefix_counts : nullptr;
      const int64_t events = session_mode
          ? std::accumulate(prefix_counts.begin(), prefix_counts.end(), int64_t{0})
          : sampleSize(sample);
      if (!sample_ok || events == 0) {
        std::cerr << "  Cannot benchmark an empty/invalid sample" << std::endl;
        point_ok = false;
        continue;
      }

      const size_t target_count = group.fill_targets.size();
      std::vector<Stats> hot_fill_execution_stats(target_count);
      std::vector<Stats> delete_maintenance_stats(target_count);
      std::vector<Stats> insert_maintenance_stats(target_count);
      bool setup_ok = true;
      std::vector<double> fill_execution_seconds;
      if (session_mode) {
        for (const auto& target : group.fill_targets)
          fill_execution_seconds.push_back(session_fill_baselines.at(target));
      } else {
        setup_ok = cleanupIndex(db, *connection, spec);
        if (setup_ok)
          setup_ok = setupIndexForBenchmark(*connection, *spec, group.fill_targets,
                                           fill_execution_seconds);
      }
      mutator.refresh();
      if (alignedExp1(*spec) || spec->name == "bi3" || spec->name == "bi5") {
        setup_ok = validateMaintenanceSubscriptions(db, group, spec->name != "bi5") && setup_ok;
        if (check_correctness)
          setup_ok =
              validateIndependentCounts(db, *spec, "benchmark-baseline") &&
              setup_ok;
      }
      const bool verify_base = session_mode || (check_correctness && check_restoration);
      const auto baseBefore = session_mode ? masters.at(group_index).fingerprint
                              : verify_base ? baseEdgeFingerprint(db, group) : "";
      if (!setup_ok) {
        std::cerr << "    setup failed; stopping this mutation group"
                  << std::endl;
        point_ok = false;
        continue;
      }
      for (size_t target = 0; target < target_count; ++target) {
        hot_fill_execution_stats[target].add(fill_execution_seconds[target]);
        std::cout << "FILL_BASELINE target=" << group.fill_targets[target]
                  << " samples=" << (session_mode ? fillRepeats() : 1) << " seconds=" << fill_execution_seconds[target]
                  << " scope=" << (session_mode ? "query_session" : "mutation_group")
                  << " reused=" << session_mode
                  << std::endl;
      }
      for (int round = 1; round <= rounds; ++round) {
        const bool warmup = round == 1;
        std::cout << "    round " << round << (warmup ? " (warmup)" : "")
                  << std::endl;
        bool round_ok = true;

        db.getFillIndexRegistry().ResetMaintenanceTiming();
        const bool delete_ok = deleteEdges(mutator, group, sample, prefix);
        round_ok =
            logMaintenancePath(db, *spec, group, false, events) && round_ok;
        std::vector<neug::FillMaintenanceTiming> delete_timing;
        delete_timing.reserve(target_count);
        for (const auto& target : group.fill_targets) {
          delete_timing.push_back(
              db.getFillIndexRegistry().GetMaintenanceTiming(target));
        }
        round_ok = delete_ok && round_ok;

        if (check_correctness && (alignedExp1(*spec) || spec->name == "bi3" || spec->name == "bi5"))
          round_ok = validateIndependentCounts(db, *spec, "benchmark-deleted") &&
                     round_ok;

        db.getFillIndexRegistry().ResetMaintenanceTiming();
        const bool insert_ok = insertEdges(mutator, group, sample, prefix);
        round_ok = logMaintenancePath(db, *spec, group, true, events) && round_ok;
        std::vector<neug::FillMaintenanceTiming> insert_timing;
        insert_timing.reserve(target_count);
        for (const auto& target : group.fill_targets) {
          insert_timing.push_back(
              db.getFillIndexRegistry().GetMaintenanceTiming(target));
        }
        round_ok = insert_ok && round_ok;

        if (session_mode) {
          const bool restored = baseEdgeFingerprint(db, group) == baseBefore;
          std::cout << "ROUND_RESTORED group=" << group.name
                    << " round=" << round << " equal=" << restored << std::endl;
          round_ok = restored && round_ok;
        }
        if (check_correctness && (alignedExp1(*spec) || spec->name == "bi3" || spec->name == "bi5"))
          round_ok = validateIndependentCounts(db, *spec, "benchmark-round-restored") && round_ok;

        if (!round_ok) {
          std::cerr << "    round failed; stopping this mutation group"
                    << std::endl;
          point_ok = false;
          break;
        }
        if (!warmup) {
          for (size_t target = 0; target < target_count; ++target) {
            delete_maintenance_stats[target].add(
                maintenanceSeconds(delete_timing[target], false));
            insert_maintenance_stats[target].add(
                maintenanceSeconds(insert_timing[target], true));
          }
        }
        for (size_t target = 0; target < target_count; ++target) {
          const double delete_maintenance =
              maintenanceSeconds(delete_timing[target], false);
          const double insert_maintenance =
              maintenanceSeconds(insert_timing[target], true);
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

      if (check_correctness && (alignedExp1(*spec) || spec->name == "bi3" || spec->name == "bi5")) {
        point_ok = validateIndependentCounts(db, *spec, "benchmark-restored") &&
                 point_ok;
      }
      if (verify_base) {
        const bool same = baseEdgeFingerprint(db, group) == baseBefore;
        std::cout << "BASE_RESTORED " << group.name << " equal=" << same
                  << std::endl;
        point_ok = same && point_ok;
      }
      for (size_t target = 0; target < target_count; ++target) {
        if (delete_maintenance_stats[target].values.empty())
          continue;
        std::cout << "  SUMMARY " << spec->name << '/' << group.name << " ("
                  << events << " base edges per round, "
                  << delete_maintenance_stats[target].values.size()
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
      if (!session_mode)
        point_ok = cleanupIndex(db, *connection, spec) && point_ok;
      if (!point_ok) break;
    }
    std::cout << "BENCHMARK_POINT_END index=" << index_name << " percentage=" << percentage
              << " ok=" << point_ok << " base_restoration_checked=" << session_mode << std::endl;
    all_ok = point_ok && all_ok;
  }
  if (session_mode && all_ok && std::getenv("NEUG_INC_FINAL_REBUILD_CHECK") != nullptr) {
    // Timed configuration check: the index maintained through every round must
    // equal a fresh build on the restored graph (outside all timing).
    std::vector<std::string> targets;
    for (const auto group_index : groups)
      for (const auto& target : spec->edge_groups[group_index].fill_targets)
        if (std::find(targets.begin(), targets.end(), target) == targets.end())
          targets.push_back(target);
    bool snap_ok = true;
    const auto maintained = snapshot(*connection, *spec, snap_ok);
    std::vector<double> ignored;
    bool rebuilt_ok = snap_ok && cleanupIndex(db, *connection, spec) &&
                      setupIndexForBenchmark(*connection, *spec, targets, ignored);
    std::vector<std::string> rebuilt;
    if (rebuilt_ok) rebuilt = snapshot(*connection, *spec, snap_ok);
    const bool equal = rebuilt_ok && snap_ok &&
                       compareIndexSnapshots(*spec, maintained, rebuilt, "session-final-rebuild");
    std::cout << "SESSION_FINAL_REBUILD index=" << index_name << " rows=" << maintained.size()
              << " equal=" << equal << std::endl;
    all_ok = equal && all_ok;
  }
  if (session_mode) {
    std::cout << "BENCHMARK_UPDATES_END index=" << index_name << " ok=" << all_ok << std::endl;
    all_ok = cleanupIndex(db, *connection, spec) && all_ok;
    std::cout << "BENCHMARK_INDEX_CLEANUP index=" << index_name
              << " ok=" << all_ok << std::endl;
  } else {
    all_ok = cleanupIndex(db, *connection) && all_ok;
  }
  connection->Close();
  connection.reset();
  db.Close();
  std::cout << "BENCHMARK_DB_CLOSE index=" << index_name << " closes=1 ok=" << all_ok << std::endl;
  return all_ok ? 0 : 1;
}

}  // namespace inc_test
