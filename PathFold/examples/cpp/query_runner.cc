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

#include <glog/logging.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cctype>
#include <cstddef>
#include <cstdint>
#include <fstream>
#include <iostream>
#include <limits>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include "neug/config.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/main/query_result.h"
#include "neug/utils/process_memory.h"

namespace {

struct ParamRow {
  size_t input_index = 0;
  std::vector<std::string> values;
};

struct Options {
  std::string db_path;
  std::string query_text;
  std::string query_file;
  std::string warmup_query_file;
  std::string param_file;
  std::string output_file;
  std::string statement_output_file;
  std::string statement_memory_output_file;
  std::string dispatcher_output_file;
  std::string memory_sample_output_file;
  std::string access_mode = "read";
  std::string db_mode = "read-write";
  int32_t threads = 0;
  int32_t query_workers = 1;
  int32_t threads_per_query = 1;
  int32_t memory_sample_ms = 50;
  int32_t memory_level = 1;
  int64_t limit = -1;
  int32_t warmup = 0;
  int32_t runs = 1;
  int32_t parallel_fill_workers = 1;
  int32_t parallel_index_workers = 1;
  int32_t parallel_index_resource_capacity = 0;
  int32_t parallel_index_thread_capacity = 0;
  int32_t parallel_index_memory_capacity_gib = 0;
  int32_t parallel_index_min_available_memory_gib = 0;
  bool parallel_fill_explicit_only = false;
  bool no_header = false;
  bool print_results = false;
  bool compact_on_close = false;
  bool checkpoint_on_close = false;
  bool final_checkpoint_no_reopen = false;
};

void PrintUsage(const char* argv0) {
  std::cerr
      << "Usage:\n"
      << "  " << argv0
      << " --db PATH (--query-file FILE | --query CYPHER) [options]\n\n"
      << "Options:\n"
      << "  --warmup-query-file FILE\n"
      << "                         Optional query template used only for warmup.\n"
      << "  --param-file FILE       Optional pipe-delimited parameter file.\n"
      << "                          Values are substituted into {} in order.\n"
      << "  --limit N              Use at most N parameter rows.\n"
      << "  --warmup N             Warmup executions per parameter row. Default: 0.\n"
      << "  --runs N               Timed executions per parameter row. Default: 1.\n"
      << "  --parallel-fill-workers N\n"
      << "                         Run disjoint node-property FILL statements in "
         "parallel. Default: 1.\n"
      << "  --parallel-fill-explicit-only\n"
      << "                         Parallelize only FILL statements marked with "
         "parallel_fill: true.\n"
      << "  --parallel-index-workers N\n"
      << "                         Execute explicitly marked index DAG tasks in "
         "parallel. Default: 1.\n"
      << "  --parallel-index-resource-capacity N\n"
      << "                         Limit concurrent task resource units. "
         "Default: 0 (unlimited).\n"
      << "  --parallel-index-thread-capacity N\n"
      << "                         Limit active internal index threads. "
         "Default: 0 (unlimited).\n"
      << "  --parallel-index-memory-capacity-gib N\n"
      << "                         Limit active task memory reservations. "
         "Default: 0 (unlimited).\n"
      << "  --parallel-index-min-available-memory-gib N\n"
      << "                         Keep this much MemAvailable after admitting "
         "a task. Default: 0 (disabled).\n"
      << "  --access-mode MODE     read/update/insert/schema. Default: read.\n"
      << "  --db-mode MODE         read-write/read-only. Default: read-write.\n"
      << "  --threads N            NeugDB max thread count. Default: engine default.\n"
      << "  --query-workers N      Dynamically dispatch read statements to N "
         "connections. Default: 1.\n"
      << "  --threads-per-query N  Internal execution threads per dispatched query. "
         "Default: 1.\n"
      << "  --memory-level N       Storage memory level (0=disk, 1=mmap). Default: 1.\n"
      << "  --output FILE          Write timing CSV to FILE instead of stdout.\n"
      << "  --statement-output FILE\n"
      << "                         Write per-statement timing CSV for timed runs.\n"
      << "  --statement-memory-output FILE\n"
      << "                         Sample process RSS for each timed statement.\n"
      << "  --dispatcher-output FILE\n"
      << "                         Write and flush per-task worker/timing/memory CSV.\n"
      << "  --memory-sample-output FILE\n"
      << "                         Write process memory and active-query samples.\n"
      << "  --memory-sample-ms N   Memory sampling interval. Default: 50.\n"
      << "  --no-header            Treat the first parameter-file row as data.\n"
      << "  --print-results        Print query results to stderr.\n"
      << "  --compact-on-close    Remove soft-deleted schema/data before shutdown.\n"
      << "  --checkpoint-on-close  Persist schema/data changes on clean shutdown.\n"
      << "  --final-checkpoint-no-reopen\n"
      << "                         Require the final statement to be CHECKPOINT and "
         "skip reopening the graph.\n";
}

std::string RequireValue(int argc, char** argv, int* index,
                         const std::string& option) {
  if (*index + 1 >= argc) {
    throw std::invalid_argument("Missing value for " + option);
  }
  ++(*index);
  return argv[*index];
}

std::pair<std::string, std::string> SplitOption(const std::string& arg) {
  auto pos = arg.find('=');
  if (pos == std::string::npos) {
    return {arg, ""};
  }
  return {arg.substr(0, pos), arg.substr(pos + 1)};
}

Options ParseOptions(int argc, char** argv) {
  Options options;
  for (int i = 1; i < argc; ++i) {
    std::string arg = argv[i];
    auto [key, inline_value] = SplitOption(arg);
    auto value = [&]() {
      if (!inline_value.empty()) {
        return inline_value;
      }
      return RequireValue(argc, argv, &i, key);
    };

    if (key == "--help" || key == "-h") {
      PrintUsage(argv[0]);
      std::exit(0);
    } else if (key == "--db") {
      options.db_path = value();
    } else if (key == "--query") {
      options.query_text = value();
    } else if (key == "--query-file") {
      options.query_file = value();
    } else if (key == "--warmup-query-file") {
      options.warmup_query_file = value();
    } else if (key == "--param-file") {
      options.param_file = value();
    } else if (key == "--output") {
      options.output_file = value();
    } else if (key == "--statement-output") {
      options.statement_output_file = value();
    } else if (key == "--statement-memory-output") {
      options.statement_memory_output_file = value();
    } else if (key == "--dispatcher-output") {
      options.dispatcher_output_file = value();
    } else if (key == "--memory-sample-output") {
      options.memory_sample_output_file = value();
    } else if (key == "--access-mode") {
      options.access_mode = value();
    } else if (key == "--db-mode") {
      options.db_mode = value();
    } else if (key == "--threads") {
      options.threads = std::stoi(value());
    } else if (key == "--query-workers") {
      options.query_workers = std::stoi(value());
    } else if (key == "--threads-per-query") {
      options.threads_per_query = std::stoi(value());
    } else if (key == "--memory-sample-ms") {
      options.memory_sample_ms = std::stoi(value());
    } else if (key == "--memory-level") {
      options.memory_level = std::stoi(value());
    } else if (key == "--limit") {
      options.limit = std::stoll(value());
    } else if (key == "--warmup") {
      options.warmup = std::stoi(value());
    } else if (key == "--runs") {
      options.runs = std::stoi(value());
    } else if (key == "--parallel-fill-workers") {
      options.parallel_fill_workers = std::stoi(value());
    } else if (key == "--parallel-fill-explicit-only") {
      options.parallel_fill_explicit_only = true;
    } else if (key == "--parallel-index-workers") {
      options.parallel_index_workers = std::stoi(value());
    } else if (key == "--parallel-index-resource-capacity") {
      options.parallel_index_resource_capacity = std::stoi(value());
    } else if (key == "--parallel-index-thread-capacity") {
      options.parallel_index_thread_capacity = std::stoi(value());
    } else if (key == "--parallel-index-memory-capacity-gib") {
      options.parallel_index_memory_capacity_gib = std::stoi(value());
    } else if (key == "--parallel-index-min-available-memory-gib") {
      options.parallel_index_min_available_memory_gib = std::stoi(value());
    } else if (key == "--no-header") {
      options.no_header = true;
    } else if (key == "--print-results") {
      options.print_results = true;
    } else if (key == "--compact-on-close") {
      options.compact_on_close = true;
    } else if (key == "--checkpoint-on-close") {
      options.checkpoint_on_close = true;
    } else if (key == "--final-checkpoint-no-reopen") {
      options.final_checkpoint_no_reopen = true;
    } else {
      throw std::invalid_argument("Unknown option: " + arg);
    }
  }

  if (options.db_path.empty()) {
    throw std::invalid_argument("--db is required");
  }
  if (options.query_text.empty() == options.query_file.empty()) {
    throw std::invalid_argument("Pass exactly one of --query or --query-file");
  }
  if (options.warmup < 0) {
    throw std::invalid_argument("--warmup must be non-negative");
  }
  if (!options.warmup_query_file.empty() && options.warmup == 0) {
    throw std::invalid_argument(
        "--warmup-query-file requires --warmup greater than 0");
  }
  if (options.runs <= 0) {
    throw std::invalid_argument("--runs must be positive");
  }
  if (options.parallel_fill_workers <= 0) {
    throw std::invalid_argument("--parallel-fill-workers must be positive");
  }
  if (options.parallel_index_workers <= 0) {
    throw std::invalid_argument("--parallel-index-workers must be positive");
  }
  if (options.parallel_index_resource_capacity < 0) {
    throw std::invalid_argument(
        "--parallel-index-resource-capacity cannot be negative");
  }
  if (options.parallel_index_thread_capacity < 0 ||
      options.parallel_index_memory_capacity_gib < 0 ||
      options.parallel_index_min_available_memory_gib < 0) {
    throw std::invalid_argument(
        "Parallel index thread and memory limits cannot be negative");
  }
  if (options.threads < 0) {
    throw std::invalid_argument("--threads must be non-negative");
  }
  if (options.query_workers <= 0) {
    throw std::invalid_argument("--query-workers must be positive");
  }
  if (options.threads_per_query <= 0) {
    throw std::invalid_argument("--threads-per-query must be positive");
  }
  if (options.memory_sample_ms <= 0) {
    throw std::invalid_argument("--memory-sample-ms must be positive");
  }
  if (options.query_workers > 1 &&
      (options.db_mode != "read-only" || options.access_mode != "read")) {
    throw std::invalid_argument(
        "--query-workers greater than 1 requires read-only database and read "
        "access mode");
  }
  if (options.query_workers > 1 &&
      (options.parallel_fill_workers != 1 ||
       options.parallel_index_workers != 1 ||
       options.final_checkpoint_no_reopen)) {
    throw std::invalid_argument(
        "--query-workers cannot be combined with index-build parallelism or "
        "final checkpoints");
  }
  if (options.memory_level < 0 || options.memory_level > 3) {
    throw std::invalid_argument("--memory-level must be between 0 and 3");
  }
  if (options.final_checkpoint_no_reopen &&
      (options.warmup != 0 || options.runs != 1)) {
    throw std::invalid_argument(
        "--final-checkpoint-no-reopen requires --warmup 0 and --runs 1");
  }
  if (options.final_checkpoint_no_reopen && options.checkpoint_on_close) {
    throw std::invalid_argument(
        "--final-checkpoint-no-reopen cannot be combined with "
        "--checkpoint-on-close");
  }
  return options;
}

std::string ReadTextFile(const std::string& path) {
  std::ifstream input(path);
  if (!input.is_open()) {
    throw std::runtime_error("Failed to open file: " + path);
  }
  std::ostringstream buffer;
  buffer << input.rdbuf();
  return buffer.str();
}

std::vector<std::string> SplitPipeLine(const std::string& line) {
  std::vector<std::string> parts;
  std::string current;
  std::istringstream stream(line);
  while (std::getline(stream, current, '|')) {
    parts.push_back(current);
  }
  if (!line.empty() && line.back() == '|') {
    parts.emplace_back();
  }
  return parts;
}

std::vector<ParamRow> LoadParams(const Options& options) {
  if (options.param_file.empty()) {
    return {ParamRow{0, {}}};
  }

  std::ifstream input(options.param_file);
  if (!input.is_open()) {
    throw std::runtime_error("Failed to open parameter file: " +
                             options.param_file);
  }

  std::vector<ParamRow> rows;
  std::string line;
  size_t line_index = 0;
  while (std::getline(input, line)) {
    if (!line.empty() && line.back() == '\r') {
      line.pop_back();
    }
    if (line.empty()) {
      ++line_index;
      continue;
    }
    if (line_index == 0 && !options.no_header) {
      ++line_index;
      continue;
    }
    if (options.limit >= 0 &&
        static_cast<int64_t>(rows.size()) >= options.limit) {
      break;
    }
    rows.push_back(ParamRow{line_index, SplitPipeLine(line)});
    ++line_index;
  }

  if (rows.empty()) {
    throw std::runtime_error("No parameter rows loaded from: " +
                             options.param_file);
  }
  return rows;
}

std::string FormatQuery(const std::string& query_template,
                        const ParamRow& params) {
  std::string output;
  output.reserve(query_template.size() + params.values.size() * 16);

  size_t cursor = 0;
  size_t param_index = 0;
  while (true) {
    auto pos = query_template.find("{}", cursor);
    if (pos == std::string::npos) {
      output.append(query_template, cursor, std::string::npos);
      break;
    }
    if (param_index >= params.values.size()) {
      throw std::runtime_error("Query template needs more parameters than row " +
                               std::to_string(params.input_index) +
                               " provides");
    }
    output.append(query_template, cursor, pos - cursor);
    output.append(params.values[param_index++]);
    cursor = pos + 2;
  }
  return output;
}

std::vector<std::string> SplitStatements(const std::string& sql) {
  std::vector<std::string> statements;
  std::string current;
  char quote = '\0';
  bool escape = false;

  for (const char ch : sql) {
    current.push_back(ch);
    if (quote != '\0') {
      if (escape) {
        escape = false;
      } else if (ch == '\\') {
        escape = true;
      } else if (ch == quote) {
        quote = '\0';
      }
      continue;
    }

    if (ch == '\'' || ch == '"') {
      quote = ch;
      continue;
    }
    if (ch == ';') {
      if (current.find_first_not_of(" \t\r\n;") != std::string::npos) {
        statements.push_back(current);
      }
      current.clear();
    }
  }

  if (current.find_first_not_of(" \t\r\n") != std::string::npos) {
    statements.push_back(current);
  }
  return statements;
}

neug::DBMode ParseDbMode(const std::string& mode) {
  if (mode == "read-only" || mode == "readonly" || mode == "ro") {
    return neug::DBMode::READ_ONLY;
  }
  if (mode == "read-write" || mode == "readwrite" || mode == "rw") {
    return neug::DBMode::READ_WRITE;
  }
  throw std::invalid_argument("Unsupported --db-mode: " + mode);
}

std::string ExtractIndexStep(const std::string& statement) {
  constexpr std::string_view kMarker = "index_step:";
  const auto marker_pos = statement.find(kMarker);
  if (marker_pos == std::string::npos) {
    size_t cursor = 0;
    while (cursor < statement.size() &&
           std::isspace(static_cast<unsigned char>(statement[cursor]))) {
      ++cursor;
    }
    constexpr std::string_view kFill = "FILL";
    if (cursor + kFill.size() > statement.size()) {
      return "";
    }
    for (size_t i = 0; i < kFill.size(); ++i) {
      if (std::toupper(static_cast<unsigned char>(statement[cursor + i])) !=
          kFill[i]) {
        return "";
      }
    }
    cursor += kFill.size();
    while (cursor < statement.size() &&
           std::isspace(static_cast<unsigned char>(statement[cursor]))) {
      ++cursor;
    }
    const auto target_begin = cursor;
    while (cursor < statement.size() &&
           !std::isspace(static_cast<unsigned char>(statement[cursor]))) {
      ++cursor;
    }
    return statement.substr(target_begin, cursor - target_begin);
  }
  auto begin = marker_pos + kMarker.size();
  while (begin < statement.size() &&
         std::isspace(static_cast<unsigned char>(statement[begin]))) {
    ++begin;
  }
  auto end = begin;
  while (end < statement.size()) {
    const char ch = statement[end];
    if (ch == '\n' || ch == '\r' || ch == '*' || ch == ';') {
      break;
    }
    ++end;
  }
  while (end > begin &&
         std::isspace(static_cast<unsigned char>(statement[end - 1]))) {
    --end;
  }
  return statement.substr(begin, end - begin);
}

std::string ExtractStatementAccessMode(const std::string& statement,
                                       const std::string& fallback) {
  constexpr std::string_view kMarker = "access_mode:";
  const auto marker_pos = statement.find(kMarker);
  if (marker_pos == std::string::npos) {
    return fallback;
  }
  auto begin = marker_pos + kMarker.size();
  while (begin < statement.size() &&
         std::isspace(static_cast<unsigned char>(statement[begin]))) {
    ++begin;
  }
  auto end = begin;
  while (end < statement.size()) {
    const char ch = statement[end];
    if (std::isspace(static_cast<unsigned char>(ch)) || ch == '*' || ch == ';') {
      break;
    }
    ++end;
  }
  return end == begin ? fallback : statement.substr(begin, end - begin);
}

bool IsFillStatement(const std::string& statement) {
  size_t cursor = 0;
  while (cursor < statement.size()) {
    while (cursor < statement.size() &&
           std::isspace(static_cast<unsigned char>(statement[cursor]))) {
      ++cursor;
    }
    if (cursor + 1 >= statement.size() || statement[cursor] != '/' ||
        statement[cursor + 1] != '*') {
      break;
    }
    const auto comment_end = statement.find("*/", cursor + 2);
    if (comment_end == std::string::npos) {
      return false;
    }
    cursor = comment_end + 2;
  }
  constexpr std::string_view kFill = "FILL";
  if (cursor + kFill.size() > statement.size()) {
    return false;
  }
  for (size_t i = 0; i < kFill.size(); ++i) {
    if (std::toupper(static_cast<unsigned char>(statement[cursor + i])) !=
        kFill[i]) {
      return false;
    }
  }
  const auto end = cursor + kFill.size();
  return end == statement.size() ||
         std::isspace(static_cast<unsigned char>(statement[end]));
}

bool IsCheckpointStatement(const std::string& statement) {
  size_t cursor = 0;
  while (cursor < statement.size()) {
    while (cursor < statement.size() &&
           std::isspace(static_cast<unsigned char>(statement[cursor]))) {
      ++cursor;
    }
    if (cursor + 1 >= statement.size() || statement[cursor] != '/' ||
        statement[cursor + 1] != '*') {
      break;
    }
    const auto comment_end = statement.find("*/", cursor + 2);
    if (comment_end == std::string::npos) {
      return false;
    }
    cursor = comment_end + 2;
  }
  constexpr std::string_view kCheckpoint = "CHECKPOINT";
  if (cursor + kCheckpoint.size() > statement.size()) {
    return false;
  }
  for (size_t i = 0; i < kCheckpoint.size(); ++i) {
    if (std::toupper(static_cast<unsigned char>(statement[cursor + i])) !=
        kCheckpoint[i]) {
      return false;
    }
  }
  cursor += kCheckpoint.size();
  while (cursor < statement.size() &&
         std::isspace(static_cast<unsigned char>(statement[cursor]))) {
    ++cursor;
  }
  if (cursor < statement.size() && statement[cursor] == ';') {
    ++cursor;
  }
  while (cursor < statement.size() &&
         std::isspace(static_cast<unsigned char>(statement[cursor]))) {
    ++cursor;
  }
  return cursor == statement.size();
}

bool IsExplicitParallelFill(const std::string& statement) {
  return statement.find("parallel_fill: true") != std::string::npos;
}

std::string ExtractCommentMarker(const std::string& statement,
                                 std::string_view marker) {
  const auto marker_pos = statement.find(marker);
  if (marker_pos == std::string::npos) {
    return "";
  }
  auto begin = marker_pos + marker.size();
  while (begin < statement.size() &&
         (statement[begin] == ' ' || statement[begin] == '\t')) {
    ++begin;
  }
  if (begin == statement.size() || statement[begin] == '\n' ||
      statement[begin] == '\r' || statement[begin] == '*') {
    return "";
  }
  auto end = begin;
  while (end < statement.size()) {
    const auto character = statement[end];
    if (character == '\n' || character == '\r' || character == '*') {
      break;
    }
    ++end;
  }
  while (end > begin &&
         std::isspace(static_cast<unsigned char>(statement[end - 1]))) {
    --end;
  }
  return statement.substr(begin, end - begin);
}

bool IsParallelIndexTask(const std::string& statement) {
  return !ExtractCommentMarker(statement, "parallel_index_task:").empty();
}

std::vector<std::string> SplitCommaSeparated(const std::string& value) {
  std::vector<std::string> result;
  std::istringstream stream(value);
  std::string item;
  while (std::getline(stream, item, ',')) {
    const auto begin = item.find_first_not_of(" \t\r\n");
    if (begin == std::string::npos) {
      continue;
    }
    const auto end = item.find_last_not_of(" \t\r\n");
    result.push_back(item.substr(begin, end - begin + 1));
  }
  return result;
}

int32_t ExtractPositiveIntMarker(const std::string& statement,
                                 std::string_view marker) {
  const auto value = ExtractCommentMarker(statement, marker);
  if (value.empty()) {
    return 0;
  }
  size_t consumed = 0;
  long parsed = 0;
  try {
    parsed = std::stol(value, &consumed);
  } catch (const std::exception&) {
    throw std::runtime_error("Invalid " + std::string(marker) + " " + value);
  }
  if (consumed != value.size() || parsed <= 0 ||
      parsed > std::numeric_limits<int32_t>::max()) {
    throw std::runtime_error("Invalid " + std::string(marker) + " " + value);
  }
  return static_cast<int32_t>(parsed);
}

int32_t ExtractNonNegativeIntMarker(const std::string& statement,
                                    std::string_view marker) {
  const auto value = ExtractCommentMarker(statement, marker);
  if (value.empty()) {
    return 0;
  }
  size_t consumed = 0;
  long parsed = 0;
  try {
    parsed = std::stol(value, &consumed);
  } catch (const std::exception&) {
    throw std::runtime_error("Invalid " + std::string(marker) + " " + value);
  }
  if (consumed != value.size() || parsed < 0 ||
      parsed > std::numeric_limits<int32_t>::max()) {
    throw std::runtime_error("Invalid " + std::string(marker) + " " + value);
  }
  return static_cast<int32_t>(parsed);
}

struct StatementTiming {
  size_t statement_index = 0;
  std::string index_step;
  double elapsed_ms = 0.0;
  size_t row_count = 0;
  uint64_t rss_start_bytes = 0;
  uint64_t rss_peak_bytes = 0;
};

struct ProcessMemorySnapshot {
  uint64_t rss_bytes = 0;
  uint64_t rss_anon_bytes = 0;
  uint64_t rss_file_bytes = 0;
  uint64_t swap_bytes = 0;
  uint64_t mem_available_bytes = 0;
};

uint64_t ReadProcKbValue(const std::string& path, std::string_view key) {
  std::ifstream input(path);
  std::string line;
  while (std::getline(input, line)) {
    if (line.compare(0, key.size(), key) != 0) {
      continue;
    }
    std::istringstream value_stream(line.substr(key.size()));
    uint64_t value_kb = 0;
    value_stream >> value_kb;
    return value_kb * 1024;
  }
  return 0;
}

ProcessMemorySnapshot ReadProcessMemorySnapshot() {
  return ProcessMemorySnapshot{
      ReadProcKbValue("/proc/self/status", "VmRSS:"),
      ReadProcKbValue("/proc/self/status", "RssAnon:"),
      ReadProcKbValue("/proc/self/status", "RssFile:"),
      ReadProcKbValue("/proc/self/status", "VmSwap:"),
      ReadProcKbValue("/proc/meminfo", "MemAvailable:")};
}

std::string CsvEscape(const std::string& value) {
  if (value.find_first_of(",\"\n\r") == std::string::npos) {
    return value;
  }
  std::string escaped = "\"";
  for (const auto ch : value) {
    if (ch == '"') {
      escaped.push_back('"');
    }
    escaped.push_back(ch);
  }
  escaped.push_back('"');
  return escaped;
}

struct TaskMemoryProfile {
  ProcessMemorySnapshot start;
  ProcessMemorySnapshot peak;
  size_t max_active_queries = 1;
};

class DispatchMemorySampler {
 public:
  DispatchMemorySampler(bool enabled, const std::string& output_path,
                        int32_t interval_ms)
      : enabled_(enabled),
        interval_(std::chrono::milliseconds(interval_ms)),
        started_at_(std::chrono::steady_clock::now()) {
    if (!output_path.empty()) {
      output_.open(output_path);
      if (!output_.is_open()) {
        throw std::runtime_error("Failed to open memory sample output: " +
                                 output_path);
      }
      output_ << "elapsed_ms,phase,rss_bytes,rss_anon_bytes,rss_file_bytes,"
                 "swap_bytes,mem_available_bytes,active_count,active_queries\n";
      output_.flush();
    }
    if (enabled_) {
      sampler_ = std::thread([this]() { SampleLoop(); });
    }
  }

  DispatchMemorySampler(const DispatchMemorySampler&) = delete;
  DispatchMemorySampler& operator=(const DispatchMemorySampler&) = delete;

  ~DispatchMemorySampler() { Stop(); }

  void SetPhase(std::string phase) {
    std::lock_guard<std::mutex> lock(mutex_);
    phase_ = std::move(phase);
  }

  uint64_t Begin(const std::string& label) {
    const auto snapshot = ReadProcessMemorySnapshot();
    const auto token = next_token_.fetch_add(1, std::memory_order_relaxed);
    std::lock_guard<std::mutex> lock(mutex_);
    ActiveTask task;
    task.label = label;
    task.profile.start = snapshot;
    task.profile.peak = snapshot;
    task.profile.max_active_queries = active_.size() + 1;
    active_.emplace(token, std::move(task));
    for (auto& [unused, active_task] : active_) {
      active_task.profile.max_active_queries =
          std::max(active_task.profile.max_active_queries, active_.size());
    }
    return token;
  }

  TaskMemoryProfile End(uint64_t token) {
    const auto snapshot = ReadProcessMemorySnapshot();
    std::lock_guard<std::mutex> lock(mutex_);
    auto iter = active_.find(token);
    if (iter == active_.end()) {
      return {};
    }
    UpdatePeak(iter->second.profile, snapshot);
    auto profile = iter->second.profile;
    active_.erase(iter);
    return profile;
  }

  void Stop() {
    if (!enabled_ || stopped_.exchange(true, std::memory_order_relaxed)) {
      return;
    }
    if (sampler_.joinable()) {
      sampler_.join();
    }
    SampleOnce();
    if (output_.is_open()) {
      output_.flush();
    }
  }

 private:
  struct ActiveTask {
    std::string label;
    TaskMemoryProfile profile;
  };

  static void UpdatePeak(TaskMemoryProfile& profile,
                         const ProcessMemorySnapshot& snapshot) {
    profile.peak.rss_bytes =
        std::max(profile.peak.rss_bytes, snapshot.rss_bytes);
    profile.peak.rss_anon_bytes =
        std::max(profile.peak.rss_anon_bytes, snapshot.rss_anon_bytes);
    profile.peak.rss_file_bytes =
        std::max(profile.peak.rss_file_bytes, snapshot.rss_file_bytes);
    profile.peak.swap_bytes =
        std::max(profile.peak.swap_bytes, snapshot.swap_bytes);
    if (profile.peak.mem_available_bytes == 0 ||
        (snapshot.mem_available_bytes != 0 &&
         snapshot.mem_available_bytes <
             profile.peak.mem_available_bytes)) {
      profile.peak.mem_available_bytes = snapshot.mem_available_bytes;
    }
  }

  void SampleLoop() {
    while (!stopped_.load(std::memory_order_relaxed)) {
      SampleOnce();
      std::this_thread::sleep_for(interval_);
    }
  }

  void SampleOnce() {
    const auto snapshot = ReadProcessMemorySnapshot();
    const auto elapsed_ms = std::chrono::duration<double, std::milli>(
                                std::chrono::steady_clock::now() - started_at_)
                                .count();
    std::lock_guard<std::mutex> lock(mutex_);
    std::string labels;
    for (auto& [unused, task] : active_) {
      UpdatePeak(task.profile, snapshot);
      task.profile.max_active_queries =
          std::max(task.profile.max_active_queries, active_.size());
      if (!labels.empty()) {
        labels.push_back('|');
      }
      labels.append(task.label);
    }
    if (output_.is_open()) {
      output_ << elapsed_ms << ',' << CsvEscape(phase_) << ','
              << snapshot.rss_bytes << ',' << snapshot.rss_anon_bytes << ','
              << snapshot.rss_file_bytes << ',' << snapshot.swap_bytes << ','
              << snapshot.mem_available_bytes << ',' << active_.size() << ','
              << CsvEscape(labels) << '\n';
      if (++samples_since_flush_ >= 20) {
        output_.flush();
        samples_since_flush_ = 0;
      }
    }
  }

  bool enabled_ = false;
  std::chrono::milliseconds interval_;
  std::chrono::steady_clock::time_point started_at_;
  std::atomic<bool> stopped_{false};
  std::atomic<uint64_t> next_token_{1};
  std::thread sampler_;
  std::mutex mutex_;
  std::unordered_map<uint64_t, ActiveTask> active_;
  std::string phase_ = "initializing";
  std::ofstream output_;
  size_t samples_since_flush_ = 0;
};

struct DispatchedStatement {
  StatementTiming timing;
  size_t worker_id = 0;
  double queue_wait_ms = 0.0;
  uint64_t rss_anon_start_bytes = 0;
  uint64_t rss_anon_peak_bytes = 0;
  size_t max_active_queries = 1;
  std::string error;
};

std::string StatementProgressLabel(const std::string& statement,
                                   size_t statement_index) {
  auto label = ExtractIndexStep(statement);
  if (!label.empty()) {
    return label;
  }
  return "statement_" + std::to_string(statement_index);
}

void LogStatementStart(const std::string& statement, size_t statement_index,
                       size_t statement_count) {
  LOG(INFO) << "Statement " << statement_index << "/" << statement_count
            << " started: "
            << StatementProgressLabel(statement, statement_index);
}

void LogStatementFinish(const std::string& statement, size_t statement_index,
                        size_t statement_count, double elapsed_ms,
                        size_t row_count) {
  LOG(INFO) << "Statement " << statement_index << "/" << statement_count
            << " finished: "
            << StatementProgressLabel(statement, statement_index)
            << ", elapsed_ms=" << elapsed_ms << ", row_count=" << row_count;
}

void LogStatementFailure(const std::string& statement, size_t statement_index,
                         size_t statement_count, double elapsed_ms,
                         const std::string& error) {
  LOG(ERROR) << "Statement " << statement_index << "/" << statement_count
             << " failed: "
             << StatementProgressLabel(statement, statement_index)
             << ", elapsed_ms=" << elapsed_ms << ", error=" << error;
}

size_t ExecuteOnce(neug::Connection* conn, const std::string& query,
                   const std::string& access_mode, bool print_results,
                   std::vector<StatementTiming>* statement_timings = nullptr,
                   int32_t parallel_fill_workers = 1,
                   bool parallel_fill_explicit_only = false,
                   int32_t parallel_index_workers = 1,
                   int32_t threads_per_index_task = 1,
                   int32_t parallel_index_resource_capacity = 0,
                   int32_t parallel_index_thread_capacity = 0,
                   uint64_t parallel_index_memory_capacity_bytes = 0,
                   uint64_t parallel_index_min_available_memory_bytes = 0,
                   bool profile_statement_memory = false,
                   neug::NeugDB* final_checkpoint_db = nullptr) {
  const auto statements = SplitStatements(query);
  if (final_checkpoint_db != nullptr &&
      (statements.empty() || !IsCheckpointStatement(statements.back()))) {
    throw std::invalid_argument(
        "--final-checkpoint-no-reopen requires CHECKPOINT as the final "
        "statement");
  }
  if (parallel_fill_workers > 1 || parallel_index_workers > 1 ||
      std::any_of(statements.begin(), statements.end(),
                  IsParallelIndexTask)) {
    size_t last_row_count = 0;
    for (size_t i = 0; i < statements.size();) {
      if (IsParallelIndexTask(statements[i])) {
        auto task_end = i + 1;
        while (task_end < statements.size() &&
               IsParallelIndexTask(statements[task_end])) {
          ++task_end;
        }

        std::unordered_map<std::string, size_t> task_ids;
        for (size_t task_index = i; task_index < task_end; ++task_index) {
          const auto task_id = ExtractCommentMarker(
              statements[task_index], "parallel_index_task:");
          if (task_id.empty() ||
              !task_ids.emplace(task_id, task_index - i).second) {
            throw std::runtime_error(
                "Parallel index task IDs must be non-empty and unique: " +
                task_id);
          }
        }

        std::vector<neug::ParallelIndexTask> tasks;
        tasks.reserve(task_end - i);
        for (size_t task_index = i; task_index < task_end; ++task_index) {
          std::vector<size_t> dependencies;
          const auto dependency_names = SplitCommaSeparated(
              ExtractCommentMarker(statements[task_index], "depends_on:"));
          dependencies.reserve(dependency_names.size());
          for (const auto& dependency_name : dependency_names) {
            const auto dependency = task_ids.find(dependency_name);
            if (dependency == task_ids.end()) {
              throw std::runtime_error("Unknown parallel index dependency: " +
                                       dependency_name);
            }
            dependencies.push_back(dependency->second);
          }
          tasks.push_back(neug::ParallelIndexTask{
              ExtractCommentMarker(statements[task_index],
                                   "parallel_index_task:"),
              statements[task_index],
              ExtractStatementAccessMode(statements[task_index], access_mode),
              std::move(dependencies),
              ExtractPositiveIntMarker(statements[task_index],
                                       "parallel_index_threads:"),
              ExtractNonNegativeIntMarker(statements[task_index],
                                          "parallel_index_priority:"),
              ExtractNonNegativeIntMarker(
                  statements[task_index], "parallel_index_resource_units:"),
              static_cast<uint64_t>(ExtractNonNegativeIntMarker(
                  statements[task_index],
                  "parallel_index_memory_reservation_gib:"))
                  << 30,
              ExtractCommentMarker(statements[task_index],
                                   "parallel_index_exclusive_group:")});
        }

        auto results = conn->QueryParallelIndexTasks(
            tasks, static_cast<size_t>(parallel_index_workers),
            parallel_index_workers == 1
                ? (threads_per_index_task > 0
                       ? threads_per_index_task
                       : static_cast<int32_t>(std::max(
                             1u, std::thread::hardware_concurrency())))
                : 1,
            profile_statement_memory, parallel_index_resource_capacity,
            parallel_index_thread_capacity,
            parallel_index_memory_capacity_bytes,
            parallel_index_min_available_memory_bytes);
        if (!results) {
          throw std::runtime_error(results.error().ToString());
        }
        for (size_t task_index = 0; task_index < results->size(); ++task_index) {
          last_row_count = results->at(task_index).result.length();
          if (statement_timings != nullptr) {
            statement_timings->push_back(StatementTiming{
                i + task_index + 1,
                ExtractIndexStep(statements[i + task_index]),
                results->at(task_index).elapsed_ms, last_row_count,
                results->at(task_index).rss_start_bytes,
                results->at(task_index).rss_peak_bytes});
          }
          if (print_results) {
            std::cerr << results->at(task_index).result.ToString() << std::endl;
          }
        }
        i = task_end;
        continue;
      }

      const bool is_parallel_fill =
          parallel_fill_workers > 1 && IsFillStatement(statements[i]) &&
          (!parallel_fill_explicit_only ||
           IsExplicitParallelFill(statements[i]));
      if (!is_parallel_fill) {
        if (statement_timings != nullptr) {
          LogStatementStart(statements[i], i + 1, statements.size());
        }
        neug::ProcessRssSampler memory_sampler(profile_statement_memory);
        const auto start = std::chrono::steady_clock::now();
        const bool is_final_checkpoint =
            final_checkpoint_db != nullptr && i + 1 == statements.size();
        if (is_final_checkpoint) {
          try {
            final_checkpoint_db->CreateFinalCheckpoint();
          } catch (const std::exception& error) {
            const auto elapsed_ms =
                std::chrono::duration<double, std::milli>(
                    std::chrono::steady_clock::now() - start)
                    .count();
            if (statement_timings != nullptr) {
              LogStatementFailure(statements[i], i + 1, statements.size(),
                                  elapsed_ms, error.what());
            }
            throw;
          }
        }
        const auto finish = std::chrono::steady_clock::now();
        if (is_final_checkpoint) {
          const auto memory_profile = memory_sampler.Finish();
          const auto elapsed_ms =
              std::chrono::duration<double, std::milli>(finish - start).count();
          last_row_count = 0;
          if (statement_timings != nullptr) {
            LogStatementFinish(statements[i], i + 1, statements.size(),
                               elapsed_ms, last_row_count);
            statement_timings->push_back(StatementTiming{
                i + 1, ExtractIndexStep(statements[i]), elapsed_ms,
                last_row_count, memory_profile.start_bytes,
                memory_profile.peak_bytes});
          }
          ++i;
          continue;
        }
        auto result = conn->Query(
            statements[i],
            ExtractStatementAccessMode(statements[i], access_mode));
        const auto query_finish = std::chrono::steady_clock::now();
        const auto memory_profile = memory_sampler.Finish();
        const auto elapsed_ms =
            std::chrono::duration<double, std::milli>(query_finish - start)
                .count();
        if (!result) {
          if (statement_timings != nullptr) {
            LogStatementFailure(statements[i], i + 1, statements.size(),
                                elapsed_ms, result.error().ToString());
          }
          throw std::runtime_error(result.error().ToString());
        }
        last_row_count = result->length();
        if (statement_timings != nullptr) {
          LogStatementFinish(statements[i], i + 1, statements.size(), elapsed_ms,
                             last_row_count);
        }
        if (statement_timings != nullptr) {
          statement_timings->push_back(StatementTiming{
              i + 1, ExtractIndexStep(statements[i]), elapsed_ms, last_row_count,
              memory_profile.start_bytes,
              memory_profile.peak_bytes});
        }
        if (print_results) {
          std::cerr << result->ToString() << std::endl;
        }
        ++i;
        continue;
      }

      auto fill_end = i + 1;
      while (fill_end < statements.size() &&
             IsFillStatement(statements[fill_end]) &&
             (!parallel_fill_explicit_only ||
              IsExplicitParallelFill(statements[fill_end]))) {
        ++fill_end;
      }
      std::vector<std::string> fill_statements(
          statements.begin() + static_cast<std::ptrdiff_t>(i),
          statements.begin() + static_cast<std::ptrdiff_t>(fill_end));
      auto results = conn->QueryParallelNodeFills(
          fill_statements, static_cast<size_t>(parallel_fill_workers), 1,
          profile_statement_memory);
      if (!results) {
        throw std::runtime_error(results.error().ToString());
      }
      for (size_t fill_index = 0; fill_index < results->size(); ++fill_index) {
        last_row_count = results->at(fill_index).result.length();
        if (statement_timings != nullptr) {
          statement_timings->push_back(StatementTiming{
              i + fill_index + 1,
              ExtractIndexStep(statements[i + fill_index]),
              results->at(fill_index).elapsed_ms, last_row_count,
              results->at(fill_index).rss_start_bytes,
              results->at(fill_index).rss_peak_bytes});
        }
        if (print_results) {
          std::cerr << results->at(fill_index).result.ToString() << std::endl;
        }
      }
      i = fill_end;
    }
    return last_row_count;
  }

  size_t last_row_count = 0;
  size_t statement_index = 0;
  for (const auto& statement : statements) {
    ++statement_index;
    if (statement_timings != nullptr) {
      LogStatementStart(statement, statement_index, statements.size());
    }
    neug::ProcessRssSampler memory_sampler(profile_statement_memory);
    auto start = std::chrono::steady_clock::now();
    const bool is_final_checkpoint =
        final_checkpoint_db != nullptr && statement_index == statements.size();
    if (is_final_checkpoint) {
      try {
        final_checkpoint_db->CreateFinalCheckpoint();
      } catch (const std::exception& error) {
        const auto elapsed_ms =
            std::chrono::duration<double, std::milli>(
                std::chrono::steady_clock::now() - start)
                .count();
        if (statement_timings != nullptr) {
          LogStatementFailure(statement, statement_index, statements.size(),
                              elapsed_ms, error.what());
        }
        throw;
      }
      const auto finish = std::chrono::steady_clock::now();
      const auto memory_profile = memory_sampler.Finish();
      const auto elapsed_ms =
          std::chrono::duration<double, std::milli>(finish - start).count();
      last_row_count = 0;
      if (statement_timings != nullptr) {
        LogStatementFinish(statement, statement_index, statements.size(),
                           elapsed_ms, last_row_count);
        statement_timings->push_back(StatementTiming{
            statement_index, ExtractIndexStep(statement), elapsed_ms,
            last_row_count, memory_profile.start_bytes,
            memory_profile.peak_bytes});
      }
      continue;
    }
    auto result =
        conn->Query(statement, ExtractStatementAccessMode(statement, access_mode));
    auto finish = std::chrono::steady_clock::now();
    const auto memory_profile = memory_sampler.Finish();
    const auto elapsed_ms =
        std::chrono::duration<double, std::milli>(finish - start).count();
    if (!result) {
      if (statement_timings != nullptr) {
        LogStatementFailure(statement, statement_index, statements.size(),
                            elapsed_ms, result.error().ToString());
      }
      throw std::runtime_error(result.error().ToString());
    }
    last_row_count = result->length();
    if (statement_timings != nullptr) {
      LogStatementFinish(statement, statement_index, statements.size(),
                         elapsed_ms, last_row_count);
    }
    if (statement_timings != nullptr) {
      statement_timings->push_back(StatementTiming{
          statement_index, ExtractIndexStep(statement),
          elapsed_ms, last_row_count});
      statement_timings->back().rss_start_bytes = memory_profile.start_bytes;
      statement_timings->back().rss_peak_bytes = memory_profile.peak_bytes;
    }
    if (print_results) {
      std::cerr << result->ToString() << std::endl;
    }
  }
  return last_row_count;
}

std::vector<DispatchedStatement> ExecuteStatementsParallel(
    const std::vector<std::shared_ptr<neug::Connection>>& connections,
    const std::string& query, const std::string& access_mode,
    int32_t threads_per_query, const std::string& phase, int32_t run,
    bool print_results, DispatchMemorySampler* memory_sampler,
    std::ofstream* statement_output_file,
    std::ofstream* statement_memory_output_file,
    std::ofstream* dispatcher_output_file) {
  const auto statements = SplitStatements(query);
  if (statements.empty()) {
    return {};
  }
  if (connections.empty()) {
    throw std::invalid_argument("Parallel query execution needs connections");
  }
  for (const auto& statement : statements) {
    const auto statement_mode =
        ExtractStatementAccessMode(statement, access_mode);
    if (statement_mode != "read" && statement_mode != "r") {
      throw std::invalid_argument(
          "Parallel query workers only support read statements: " +
          StatementProgressLabel(statement, 0));
    }
    if (IsFillStatement(statement) || IsCheckpointStatement(statement)) {
      throw std::invalid_argument(
          "Parallel query workers do not support FILL or CHECKPOINT");
    }
  }

  memory_sampler->SetPhase(phase);
  const auto dispatch_start = std::chrono::steady_clock::now();
  std::atomic<size_t> next_statement{0};
  std::atomic<bool> cancelled{false};
  std::vector<DispatchedStatement> executions(statements.size());
  std::vector<uint8_t> completed(statements.size(), 0);
  std::mutex output_mutex;
  std::mutex error_mutex;
  std::string first_error;

  auto write_execution = [&](const DispatchedStatement& execution,
                             bool succeeded) {
    std::lock_guard<std::mutex> lock(output_mutex);
    const auto rss_delta =
        execution.timing.rss_peak_bytes > execution.timing.rss_start_bytes
            ? execution.timing.rss_peak_bytes -
                  execution.timing.rss_start_bytes
            : 0;
    const auto rss_anon_delta =
        execution.rss_anon_peak_bytes > execution.rss_anon_start_bytes
            ? execution.rss_anon_peak_bytes -
                  execution.rss_anon_start_bytes
            : 0;
    if (succeeded && phase == "timed" && statement_output_file != nullptr) {
      *statement_output_file
          << 0 << ',' << run << ',' << execution.timing.statement_index << ','
          << execution.timing.index_step << ',' << execution.timing.elapsed_ms
          << ',' << execution.timing.row_count << '\n';
      statement_output_file->flush();
    }
    if (succeeded && phase == "timed" &&
        statement_memory_output_file != nullptr) {
      *statement_memory_output_file
          << 0 << ',' << run << ',' << execution.timing.statement_index << ','
          << execution.timing.index_step << ','
          << execution.timing.rss_start_bytes << ','
          << execution.timing.rss_peak_bytes << ',' << rss_delta << '\n';
      statement_memory_output_file->flush();
    }
    if (dispatcher_output_file != nullptr) {
      *dispatcher_output_file
          << phase << ',' << run << ',' << execution.timing.statement_index
          << ',' << execution.timing.index_step << ',' << execution.worker_id
          << ',' << execution.queue_wait_ms << ','
          << execution.timing.elapsed_ms << ',' << execution.timing.row_count
          << ',' << execution.timing.rss_start_bytes << ','
          << execution.timing.rss_peak_bytes << ',' << rss_delta << ','
          << execution.rss_anon_start_bytes << ','
          << execution.rss_anon_peak_bytes << ',' << rss_anon_delta << ','
          << execution.max_active_queries << ','
          << (succeeded ? "ok" : "error") << ','
          << CsvEscape(execution.error) << '\n';
      dispatcher_output_file->flush();
    }
  };

  auto worker = [&](size_t worker_id) {
    const auto& connection = connections[worker_id];
    while (!cancelled.load(std::memory_order_relaxed)) {
      const auto statement_index =
          next_statement.fetch_add(1, std::memory_order_relaxed);
      if (statement_index >= statements.size()) {
        break;
      }
      const auto& statement = statements[statement_index];
      const auto label =
          StatementProgressLabel(statement, statement_index + 1);
      DispatchedStatement execution;
      execution.worker_id = worker_id;
      execution.timing.statement_index = statement_index + 1;
      execution.timing.index_step = label;
      execution.queue_wait_ms =
          std::chrono::duration<double, std::milli>(
              std::chrono::steady_clock::now() - dispatch_start)
              .count();
      const auto memory_token =
          memory_sampler->Begin(phase + ":" + label);
      const auto started_at = std::chrono::steady_clock::now();
      bool memory_profile_finished = false;
      LOG(INFO) << "Worker " << worker_id << " statement "
                << statement_index + 1 << "/" << statements.size()
                << " started: " << label;

      auto finish_profile = [&]() {
        if (memory_profile_finished) {
          return;
        }
        execution.timing.elapsed_ms =
            std::chrono::duration<double, std::milli>(
                std::chrono::steady_clock::now() - started_at)
                .count();
        const auto memory_profile = memory_sampler->End(memory_token);
        execution.timing.rss_start_bytes = memory_profile.start.rss_bytes;
        execution.timing.rss_peak_bytes = memory_profile.peak.rss_bytes;
        execution.rss_anon_start_bytes = memory_profile.start.rss_anon_bytes;
        execution.rss_anon_peak_bytes = memory_profile.peak.rss_anon_bytes;
        execution.max_active_queries = memory_profile.max_active_queries;
        memory_profile_finished = true;
      };
      auto record_failure = [&](std::string error) {
        finish_profile();
        execution.error = std::move(error);
        LOG(ERROR) << "Worker " << worker_id << " statement "
                   << statement_index + 1 << "/" << statements.size()
                   << " failed: " << label
                   << ", elapsed_ms=" << execution.timing.elapsed_ms
                   << ", error=" << execution.error;
        executions[statement_index] = execution;
        completed[statement_index] = true;
        write_execution(execution, false);
        {
          std::lock_guard<std::mutex> lock(error_mutex);
          if (first_error.empty()) {
            first_error = label + ": " + execution.error;
          }
        }
        cancelled.store(true, std::memory_order_relaxed);
      };

      try {
        auto result = connection->Query(
            statement, ExtractStatementAccessMode(statement, access_mode),
            neug::execution::ParamsMap{}, threads_per_query);
        finish_profile();
        if (!result) {
          record_failure(result.error().ToString());
          break;
        }

        execution.timing.row_count = result->length();
        LOG(INFO) << "Worker " << worker_id << " statement "
                  << statement_index + 1 << "/" << statements.size()
                  << " finished: " << label
                  << ", elapsed_ms=" << execution.timing.elapsed_ms
                  << ", row_count=" << execution.timing.row_count;
        if (print_results) {
          std::lock_guard<std::mutex> lock(output_mutex);
          std::cerr << "[" << label << "]\n"
                    << result->ToString() << std::endl;
        }
        executions[statement_index] = execution;
        completed[statement_index] = true;
        write_execution(execution, true);
      } catch (const std::exception& error) {
        record_failure(error.what());
        break;
      } catch (...) {
        record_failure("unknown exception");
        break;
      }
    }
  };

  const auto worker_count =
      std::min(connections.size(), statements.size());
  std::vector<std::thread> workers;
  workers.reserve(worker_count);
  for (size_t worker_id = 0; worker_id < worker_count; ++worker_id) {
    workers.emplace_back(worker, worker_id);
  }
  for (auto& thread : workers) {
    thread.join();
  }
  if (!first_error.empty()) {
    throw std::runtime_error("Parallel query execution failed: " +
                             first_error);
  }
  for (size_t index = 0; index < completed.size(); ++index) {
    if (!completed[index]) {
      throw std::runtime_error(
          "Parallel query execution did not complete statement " +
          std::to_string(index + 1));
    }
  }
  return executions;
}

}  // namespace

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;

  try {
    Options options = ParseOptions(argc, argv);
    const std::string query_template = options.query_file.empty()
                                           ? options.query_text
                                           : ReadTextFile(options.query_file);
    const std::string warmup_query_template =
        options.warmup_query_file.empty()
            ? query_template
            : ReadTextFile(options.warmup_query_file);
    const auto params = LoadParams(options);
    if (options.final_checkpoint_no_reopen && params.size() != 1) {
      throw std::invalid_argument(
          "--final-checkpoint-no-reopen requires exactly one parameter row");
    }
    if (options.query_workers > 1 && params.size() != 1) {
      throw std::invalid_argument(
          "--query-workers greater than 1 requires one formatted query row");
    }

    neug::NeugDB db;
    neug::NeugDBConfig db_config(options.db_path, options.threads);
    db_config.mode = ParseDbMode(options.db_mode);
    db_config.planner_kind = "gopt";
    db_config.enable_auto_compaction = false;
    db_config.memory_level = options.memory_level;
    db_config.compact_csr = true;
    db_config.compact_on_close = options.compact_on_close;
    db_config.checkpoint_on_close = options.checkpoint_on_close;
    CHECK(db.Open(db_config))
        << "Failed to open database: " << options.db_path;
    std::vector<std::shared_ptr<neug::Connection>> connections;
    connections.reserve(static_cast<size_t>(options.query_workers));
    for (int32_t worker = 0; worker < options.query_workers; ++worker) {
      connections.push_back(db.Connect());
    }
    auto conn = connections.front();

    std::ofstream output_file;
    std::ostream* output = &std::cout;
    if (!options.output_file.empty()) {
      output_file.open(options.output_file);
      if (!output_file.is_open()) {
        throw std::runtime_error("Failed to open output file: " +
                                 options.output_file);
      }
      output = &output_file;
    }

    std::ofstream statement_output_file;
    if (!options.statement_output_file.empty()) {
      statement_output_file.open(options.statement_output_file);
      if (!statement_output_file.is_open()) {
        throw std::runtime_error("Failed to open statement output file: " +
                                 options.statement_output_file);
      }
      statement_output_file
          << "param_index,run,statement_index,index_step,elapsed_ms,row_count\n";
    }

    std::ofstream statement_memory_output_file;
    if (!options.statement_memory_output_file.empty()) {
      statement_memory_output_file.open(options.statement_memory_output_file);
      if (!statement_memory_output_file.is_open()) {
        throw std::runtime_error("Failed to open statement memory output file: " +
                                 options.statement_memory_output_file);
      }
      statement_memory_output_file
          << "param_index,run,statement_index,index_step,rss_start_bytes,"
             "rss_peak_bytes,rss_peak_delta_bytes\n";
    }

    std::ofstream dispatcher_output_file;
    if (!options.dispatcher_output_file.empty()) {
      dispatcher_output_file.open(options.dispatcher_output_file);
      if (!dispatcher_output_file.is_open()) {
        throw std::runtime_error("Failed to open dispatcher output file: " +
                                 options.dispatcher_output_file);
      }
      dispatcher_output_file
          << "phase,run,statement_index,index_step,worker_id,queue_wait_ms,"
             "elapsed_ms,row_count,rss_start_bytes,rss_peak_bytes,"
             "rss_peak_delta_bytes,rss_anon_start_bytes,rss_anon_peak_bytes,"
             "rss_anon_peak_delta_bytes,max_active_queries,status,error\n";
      dispatcher_output_file.flush();
    }

    DispatchMemorySampler dispatch_memory_sampler(
        options.query_workers > 1, options.memory_sample_output_file,
        options.memory_sample_ms);

    *output << "param_index,run,elapsed_ms,row_count\n";
    output->flush();
    for (const auto& param_row : params) {
      const auto query = FormatQuery(query_template, param_row);
      const auto warmup_query =
          FormatQuery(warmup_query_template, param_row);

      if (options.query_workers > 1) {
        for (int32_t i = 0; i < options.warmup; ++i) {
          LOG(INFO) << "Parallel warmup " << i + 1 << "/" << options.warmup
                    << " started with " << options.query_workers
                    << " workers and " << options.threads_per_query
                    << " threads per query";
          const auto warmup_start = std::chrono::steady_clock::now();
          ExecuteStatementsParallel(
              connections, warmup_query, options.access_mode,
              options.threads_per_query, "warmup", i, options.print_results,
              &dispatch_memory_sampler, nullptr, nullptr,
              options.dispatcher_output_file.empty()
                  ? nullptr
                  : &dispatcher_output_file);
          const auto warmup_elapsed_ms =
              std::chrono::duration<double, std::milli>(
                  std::chrono::steady_clock::now() - warmup_start)
                  .count();
          LOG(INFO) << "Parallel warmup " << i + 1 << "/" << options.warmup
                    << " finished, elapsed_ms=" << warmup_elapsed_ms;
        }

        for (int32_t run = 0; run < options.runs; ++run) {
          LOG(INFO) << "Parallel timed run " << run + 1 << "/"
                    << options.runs << " started with "
                    << options.query_workers << " workers and "
                    << options.threads_per_query << " threads per query";
          const auto timed_start = std::chrono::steady_clock::now();
          auto executions = ExecuteStatementsParallel(
              connections, query, options.access_mode,
              options.threads_per_query, "timed", run, options.print_results,
              &dispatch_memory_sampler,
              options.statement_output_file.empty()
                  ? nullptr
                  : &statement_output_file,
              options.statement_memory_output_file.empty()
                  ? nullptr
                  : &statement_memory_output_file,
              options.dispatcher_output_file.empty()
                  ? nullptr
                  : &dispatcher_output_file);
          const auto timed_elapsed_ms =
              std::chrono::duration<double, std::milli>(
                  std::chrono::steady_clock::now() - timed_start)
                  .count();
          const auto row_count =
              executions.empty() ? 0 : executions.back().timing.row_count;
          *output << param_row.input_index << ',' << run << ','
                  << timed_elapsed_ms << ',' << row_count << '\n';
          output->flush();
          LOG(INFO) << "Parallel timed run " << run + 1 << "/"
                    << options.runs
                    << " finished, elapsed_ms=" << timed_elapsed_ms
                    << ", statements=" << executions.size();
        }
        continue;
      }

      for (int32_t i = 0; i < options.warmup; ++i) {
        LOG(INFO) << "Warmup " << i + 1 << "/" << options.warmup
                  << " started for parameter row " << param_row.input_index;
        const auto warmup_start = std::chrono::steady_clock::now();
        std::vector<StatementTiming> warmup_statement_timings;
        ExecuteOnce(conn.get(), warmup_query, options.access_mode,
                    options.print_results, &warmup_statement_timings,
                    options.parallel_fill_workers,
                    options.parallel_fill_explicit_only,
                    options.parallel_index_workers, options.threads,
                    options.parallel_index_resource_capacity,
                    options.parallel_index_thread_capacity,
                    static_cast<uint64_t>(
                        options.parallel_index_memory_capacity_gib)
                        << 30,
                    static_cast<uint64_t>(
                        options.parallel_index_min_available_memory_gib)
                        << 30,
                    false);
        const auto warmup_finish = std::chrono::steady_clock::now();
        const auto warmup_elapsed_ms =
            std::chrono::duration_cast<std::chrono::milliseconds>(
                warmup_finish - warmup_start)
                .count();
        LOG(INFO) << "Warmup " << i + 1 << "/" << options.warmup
                  << " finished for parameter row " << param_row.input_index
                  << ", elapsed_ms=" << warmup_elapsed_ms;
      }

      for (int32_t run = 0; run < options.runs; ++run) {
        LOG(INFO) << "Timed run " << run + 1 << "/" << options.runs
                  << " started for parameter row " << param_row.input_index;
        std::vector<StatementTiming> statement_timings;
        const bool collect_statement_details =
            !options.statement_output_file.empty() ||
            !options.statement_memory_output_file.empty();
        auto start = std::chrono::steady_clock::now();
        const size_t row_count =
            ExecuteOnce(conn.get(), query, options.access_mode,
                        options.print_results,
                        collect_statement_details ? &statement_timings
                                                  : nullptr,
                        options.parallel_fill_workers,
                        options.parallel_fill_explicit_only,
                        options.parallel_index_workers,
                        options.threads,
                        options.parallel_index_resource_capacity,
                        options.parallel_index_thread_capacity,
                        static_cast<uint64_t>(
                            options.parallel_index_memory_capacity_gib)
                            << 30,
                        static_cast<uint64_t>(
                            options.parallel_index_min_available_memory_gib)
                            << 30,
                        !options.statement_memory_output_file.empty(),
                        options.final_checkpoint_no_reopen ? &db : nullptr);
        auto finish = std::chrono::steady_clock::now();
        const auto elapsed_us =
            std::chrono::duration_cast<std::chrono::microseconds>(finish -
                                                                  start)
                .count();
        *output << param_row.input_index << ',' << run << ','
                << static_cast<double>(elapsed_us) / 1000.0 << ','
                << row_count << '\n';
        LOG(INFO) << "Timed run " << run + 1 << "/" << options.runs
                  << " finished for parameter row " << param_row.input_index
                  << ", elapsed_ms="
                  << static_cast<double>(elapsed_us) / 1000.0
                  << ", row_count=" << row_count;
        for (const auto& timing : statement_timings) {
          if (!options.statement_output_file.empty()) {
            statement_output_file << param_row.input_index << ',' << run << ','
                                  << timing.statement_index << ','
                                  << timing.index_step << ','
                                  << timing.elapsed_ms << ','
                                  << timing.row_count << '\n';
          }
          if (!options.statement_memory_output_file.empty()) {
            const auto peak_delta =
                timing.rss_peak_bytes > timing.rss_start_bytes
                    ? timing.rss_peak_bytes - timing.rss_start_bytes
                    : 0;
            statement_memory_output_file
                << param_row.input_index << ',' << run << ','
                << timing.statement_index << ',' << timing.index_step << ','
                << timing.rss_start_bytes << ',' << timing.rss_peak_bytes << ','
                << peak_delta << '\n';
          }
        }
      }
    }

    dispatch_memory_sampler.Stop();
    for (auto& connection : connections) {
      connection->Close();
    }
    db.Close();
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "query_runner error: " << error.what() << std::endl;
    PrintUsage(argv[0]);
    return 1;
  }
}
