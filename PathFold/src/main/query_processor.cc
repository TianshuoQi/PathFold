#include "neug/compiler/parser/copy.h"
#include "neug/compiler/parser/expression/parsed_function_expression.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/query/reading_clause/in_query_call_clause.h"
#include "neug/compiler/parser/query/regular_query.h"
#include "neug/compiler/parser/standalone_call_function.h"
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

#include "neug/main/query_processor.h"

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <charconv>
#include <cmath>
#include <limits>
#include <condition_variable>
#include <cstdlib>
#include <deque>
#include <fstream>
#include <mutex>
#include <optional>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <unordered_set>

#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/sink.h"
#include "neug/execution/execute/plan_parser.h"
#include "neug/main/neug_db.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/utils/pb_utils.h"
#include "neug/utils/process_memory.h"

namespace neug {

namespace {

// Specialize read plans with validated, typed parameter values. The complete
// specialized query is the cache key, so changing a timestamp/window/key never
// reuses a proof made for another value. Unknown literal types stay on the
// ordinary parameterized execution path.
std::optional<std::string> parameter_literal(const execution::Value& value) {
  const auto quoted = [](const std::string& text) -> std::optional<std::string> {
    if (text.find('\0') != std::string::npos) return std::nullopt;
    // NeuG's lexer accepts literal control characters inside strings, while
    // its transformer removes escape backslashes without JSON decoding.
    // Escape only the delimiter and backslash; keep other bytes unchanged.
    std::string result = "\"";
    for (const char ch : text) {
      if (ch == '\\' || ch == '"') result += '\\';
      result += ch;
    }
    return result + '"';
  };
  if (value.IsNull()) return std::nullopt;
  switch (value.type().id()) {
  case DataTypeId::kBoolean: return value.GetValue<bool>() ? "true" : "false";
  case DataTypeId::kInt32: return "CAST(" + value.to_string() + " AS INT32)";
  case DataTypeId::kUInt32: return "CAST(" + value.to_string() + " AS UINT32)";
  case DataTypeId::kInt64: return value.to_string();
  case DataTypeId::kUInt64:
    if (value.GetValue<uint64_t>() > static_cast<uint64_t>(std::numeric_limits<int64_t>::max())) return std::nullopt;
    return "CAST(" + value.to_string() + " AS UINT64)";
  case DataTypeId::kDouble: case DataTypeId::kFloat: {
    const auto number = value.type().id() == DataTypeId::kDouble ? value.GetValue<double>() : static_cast<double>(value.GetValue<float>());
    if (!std::isfinite(number)) return std::nullopt;
    char buffer[128]; const auto result = std::to_chars(buffer, buffer + sizeof(buffer), number, std::chars_format::general, std::numeric_limits<double>::max_digits10);
    if (result.ec != std::errc{}) return std::nullopt;
    std::string text(buffer, result.ptr);
    if (text.find_first_of(".eE") == std::string::npos) text += ".0";
    return value.type().id() == DataTypeId::kFloat ? "CAST(" + text + " AS FLOAT)" : text;
  }
  case DataTypeId::kVarchar: return quoted(execution::StringValue::Get(value));
  case DataTypeId::kDate: case DataTypeId::kTimestampMs: {
    const auto text = quoted(value.to_string()); if (!text) return std::nullopt;
    return std::string(value.type().id() == DataTypeId::kDate ? "DATE(" : "TIMESTAMP(") + *text + ")";
  }
  case DataTypeId::kList: {
    std::string text = "[";
    for (const auto& child : execution::ListValue::GetChildren(value)) {
      const auto literal = parameter_literal(child); if (!literal) return std::nullopt;
      if (text.size() > 1) text += ",";
      text += *literal;
    }
    return text + "]";
  }
  default: return std::nullopt;
  }
}

std::optional<std::string> specialize_parameterized_read(
    const std::string& query, const execution::ParamsMap& parameters) {
  if (parameters.empty()) return std::nullopt;
  // Memoize only the pure text substitution, never a plan or index proof.
  // The normal plan cache still handles catalog invalidation on every call.
  // Compare the typed values before formatting them: timestamp formatting is
  // the expensive part of this path, and an unchanged small query repeats it
  // on every execution.
  struct SubstitutionCache {
    std::string query;
    execution::ParamsMap parameters;
    std::optional<std::string> result;
  };
  static thread_local SubstitutionCache previous;
  if (previous.query == query && previous.parameters == parameters)
    return previous.result;
  std::unordered_map<std::string, std::string> literals;
  for (const auto& [name, value] : parameters) {
    const auto literal = parameter_literal(value); if (!literal) return std::nullopt;
    literals.emplace(name, *literal);
  }
  std::string result; bool changed = false;
  for (size_t i = 0; i < query.size();) {
    const auto start = i;
    const char ch = query[i];
    if (ch == '\'' || ch == '"' || ch == '`') {
      const char quote = ch; ++i;
      while (i < query.size()) {
        if (query[i] == '\\' && quote != '`') i += std::min<size_t>(2, query.size() - i);
        else if (query[i++] == quote) { if (i < query.size() && query[i] == quote) ++i; else break; }
      }
    } else if (ch == '/' && i + 1 < query.size() && query[i + 1] == '/') {
      const auto end = query.find_first_of("\r\n", i + 2); i = end == std::string::npos ? query.size() : end;
    } else if (ch == '/' && i + 1 < query.size() && query[i + 1] == '*') {
      i += 2; size_t depth = 1;
      while (i < query.size() && depth) {
        if (i + 1 < query.size() && query[i] == '/' && query[i + 1] == '*') { ++depth; i += 2; }
        else if (i + 1 < query.size() && query[i] == '*' && query[i + 1] == '/') { --depth; i += 2; }
        else ++i;
      }
    } else if (ch == '$') {
      ++i; std::string name;
      if (i < query.size() && query[i] == '`') {
        ++i; bool closed = false;
        while (i < query.size()) {
          if (query[i] == '`') {
            ++i; if (i < query.size() && query[i] == '`') { name += '`'; ++i; } else { closed = true; break; }
          } else name += query[i++];
        }
        if (!closed) return std::nullopt;
      } else {
        while (i < query.size() && (std::isalnum(static_cast<unsigned char>(query[i])) || query[i] == '_' || static_cast<unsigned char>(query[i]) >= 128)) name += query[i++];
      }
      const auto found = literals.find(name); if (found == literals.end()) return std::nullopt;
      result += "(" + found->second + ")"; changed = true; continue;
    } else ++i;
    result.append(query, start, i - start);
  }
  previous.query = query;
  previous.parameters = parameters;
  previous.result = changed ? std::optional<std::string>(std::move(result)) : std::nullopt;
  return previous.result;
}

// Reuse a specialization decision while the exact parameterized and literal
// cache entries are alive. Catalog changes replace those entries.
struct ReadSpecializationDecision {
  const QueryProcessor* owner = nullptr;
  std::weak_ptr<execution::CacheValue> plan;
  std::weak_ptr<execution::CacheValue> literal_plan;
  bool no_literal_gain = false;
  uint64_t cache_version = 0;
  std::string query;
  execution::ParamsMap parameters;
  std::string rewrite_targets;
  std::string policy;

  bool matches(const QueryProcessor* current_owner,
               const std::shared_ptr<execution::CacheValue>& current_plan,
               const std::string& current_query,
               const execution::ParamsMap& current_parameters,
               uint64_t current_version) const {
    const auto held = plan.lock();
    const auto* targets = std::getenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS");
    const auto* current_policy = std::getenv("NEUG_READ_SPECIALIZATION");
    return owner == current_owner && cache_version == current_version &&
           held && held == current_plan &&
           query == current_query && parameters == current_parameters &&
           rewrite_targets == (targets ? targets : "") &&
           policy == (current_policy ? current_policy : "");
  }

  std::optional<std::shared_ptr<execution::CacheValue>> lookup(
      const QueryProcessor* current_owner,
      const std::shared_ptr<execution::CacheValue>& current_plan,
      const std::string& current_query,
      const execution::ParamsMap& current_parameters,
      uint64_t current_version) const {
    if (!matches(current_owner, current_plan, current_query,
                 current_parameters, current_version)) return std::nullopt;
    if (no_literal_gain) return std::shared_ptr<execution::CacheValue>{};
    const auto held = literal_plan.lock();
    if (!held) return std::nullopt;
    return held;
  }

  void remember(const QueryProcessor* current_owner,
                const std::shared_ptr<execution::CacheValue>& current_plan,
                const std::string& current_query,
                const execution::ParamsMap& current_parameters,
                uint64_t current_version,
                const std::shared_ptr<execution::CacheValue>& selected_literal) {
    owner = current_owner;
    plan = current_plan;
    literal_plan = selected_literal;
    no_literal_gain = !selected_literal;
    cache_version = current_version;
    query = current_query;
    parameters = current_parameters;
    const auto* targets = std::getenv("NEUG_INDEX_REWRITE_ALLOW_TARGETS");
    rewrite_targets = targets ? targets : "";
    const auto* current_policy = std::getenv("NEUG_READ_SPECIALIZATION");
    policy = current_policy ? current_policy : "";
  }
};

ReadSpecializationDecision& last_read_specialization_decision() {
  static thread_local ReadSpecializationDecision decision;
  return decision;
}

// Refresh errors must not make the invalid index impossible to inspect/drop.
// Parse an allowlist of graph-free statements; a CALL followed by MATCH, an
// embedded subquery, or a second statement must still fail closed.
bool is_fill_recovery_query(const std::string& text) {
  using common::ExpressionType;
  auto scalar = [](const parser::ParsedExpression* expression) {
    return expression &&
        (expression->getExpressionType() == ExpressionType::LITERAL ||
         expression->getExpressionType() == ExpressionType::PARAMETER);
  };
  auto management = [&](const parser::ParsedExpression* expression) {
    const auto* call = dynamic_cast<const parser::ParsedFunctionExpression*>(expression);
    if (!call) return false;
    auto name = call->getFunctionName();
    std::transform(name.begin(), name.end(), name.begin(),
                   [](unsigned char c) { return std::tolower(c); });
    if (name != "drop_index" && name != "show_indexes") return false;
    for (size_t i = 0; i < call->getNumChildren(); ++i)
      if (!scalar(call->getChild(i))) return false;
    return true;
  };
  try {
    auto statements = parser::Parser::parseQuery(text);
    if (statements.size() != 1) return false;
    const auto& statement = *statements.front();
    if (statement.getStatementType() == common::StatementType::STANDALONE_CALL_FUNCTION)
      return management(statement.constCast<parser::StandaloneCallFunction>().getFunctionExpression());
    if (statement.getStatementType() != common::StatementType::QUERY) return false;
    const auto& query = statement.constCast<parser::RegularQuery>();
    if (query.getNumSingleQueries() != 1 || !query.getPreQueryPart().empty() ||
        query.getPostSingleQuery() || !query.getPreQueryExprs().empty()) return false;
    const auto* part = query.getSingleQuery(0);
    if (part->getNumQueryParts() || part->getNumUpdatingClauses() ||
        part->getNumReadingClauses() > 1) return false;
    const bool hasCall = part->getNumReadingClauses() == 1;
    if (hasCall) {
      const auto* clause = part->getReadingClause(0);
      if (clause->getClauseType() != common::ClauseType::IN_QUERY_CALL ||
          clause->hasWherePredicate() ||
          !management(clause->constCast<parser::InQueryCallClause>().getFunctionExpression()))
        return false;
    }
    if (!part->hasReturnClause()) return hasCall;
    const auto* body = part->getReturnClause()->getProjectionBody();
    if (body->hasOrderByExpressions() || body->hasSkipExpression() || body->hasLimitExpression())
      return false;
    for (const auto& expression : body->getProjectionExpressions())
      if (!scalar(expression.get()) &&
          !(hasCall && (expression->getExpressionType() == ExpressionType::VARIABLE ||
                       expression->getExpressionType() == ExpressionType::STAR)))
        return false;
    return true;
  } catch (const std::exception&) {
    return false;
  }
}

using FillProfileClock = std::chrono::steady_clock;
using FillProfileTimePoint = FillProfileClock::time_point;

uint64_t read_available_memory_bytes() {
#if defined(__linux__)
  std::ifstream meminfo("/proc/meminfo");
  std::string key;
  uint64_t value_kib = 0;
  std::string unit;
  while (meminfo >> key >> value_kib >> unit) {
    if (key == "MemAvailable:") {
      return value_kib * 1024;
    }
  }
#endif
  return 0;
}

bool is_fill_statement(const std::string& query) {
  size_t offset = 0;
  while (offset < query.size()) {
    while (offset < query.size() &&
           std::isspace(static_cast<unsigned char>(query[offset]))) {
      ++offset;
    }
    if (query.compare(offset, 2, "/*") == 0) {
      const auto comment_end = query.find("*/", offset + 2);
      if (comment_end == std::string::npos) {
        return false;
      }
      offset = comment_end + 2;
      continue;
    }
    if (query.compare(offset, 2, "//") == 0) {
      const auto line_end = query.find('\n', offset + 2);
      if (line_end == std::string::npos) {
        return false;
      }
      offset = line_end + 1;
      continue;
    }
    break;
  }
  constexpr std::string_view keyword = "FILL";
  if (query.size() - offset < keyword.size()) {
    return false;
  }
  for (size_t index = 0; index < keyword.size(); ++index) {
    if (std::toupper(static_cast<unsigned char>(query[offset + index])) !=
        keyword[index]) {
      return false;
    }
  }
  return query.size() == offset + keyword.size() ||
         std::isspace(
             static_cast<unsigned char>(query[offset + keyword.size()]));
}

bool profile_fill_enabled() {
  const auto* value = std::getenv("NEUG_PROFILE_FILL");
  return value != nullptr && std::string_view(value) == "1";
}

uint64_t fill_statement_id(std::string_view query) {
  // Stable FNV-1a identifier keeps concurrent profiles distinguishable without
  // logging the complete query text.
  uint64_t hash = 14695981039346656037ULL;
  for (const auto character : query) {
    hash ^= static_cast<unsigned char>(character);
    hash *= 1099511628211ULL;
  }
  return hash;
}

std::string fill_profile_label() {
  const auto* value = std::getenv("NEUG_FILL_PROFILE_LABEL");
  std::string label = value == nullptr ? "unlabeled" : value;
  for (auto& character : label) {
    if (!std::isalnum(static_cast<unsigned char>(character)) &&
        character != '-' && character != '_' && character != '.') {
      character = '_';
    }
  }
  return label.empty() ? "unlabeled" : label;
}

FillProfileTimePoint fill_profile_now(bool enabled) {
  return enabled ? FillProfileClock::now() : FillProfileTimePoint{};
}

double fill_profile_elapsed_ms(FillProfileTimePoint started,
                               FillProfileTimePoint finished) {
  return std::chrono::duration<double, std::milli>(finished - started).count();
}

void log_fill_profile_phase(const std::string& query, std::string_view phase,
                            FillProfileTimePoint started) {
  LOG(INFO) << "NEUG_FILL_PROFILE statement_id=" << fill_statement_id(query)
            << " label=" << fill_profile_label() << " phase=" << phase
            << " elapsed_ms="
            << fill_profile_elapsed_ms(started, FillProfileClock::now());
}

void log_fill_operator_node(const execution::OprTimer& timer,
                            uint64_t statement_id, const std::string& label,
                            const std::string& path) {
  LOG(INFO) << "NEUG_FILL_PROFILE statement_id=" << statement_id
            << " label=" << label << " phase=operator path=" << path
            << " name=" << timer.name()
            << " elapsed_ms=" << timer.self_elapsed_ms()
            << " output_rows=" << timer.num_tuples();
  for (size_t index = 0; index < timer.children().size(); ++index) {
    log_fill_operator_node(*timer.children()[index], statement_id, label,
                           path + "." + std::to_string(index));
  }
}

void log_fill_operator_profile(const execution::OprTimer& timer,
                               uint64_t statement_id,
                               const std::string& label) {
  const execution::OprTimer* current = &timer;
  size_t operator_index = 0;
  while (current != nullptr) {
    log_fill_operator_node(*current, statement_id, label,
                           std::to_string(operator_index));
    current = current->next();
    ++operator_index;
  }
}

void log_fill_profile_summary(const execution::OprTimer& timer,
                              const std::string& query, int32_t num_threads,
                              size_t materialized_rows,
                              FillProfileTimePoint execution_started,
                              FillProfileTimePoint pipeline_started,
                              FillProfileTimePoint pipeline_finished,
                              FillProfileTimePoint result_started,
                              FillProfileTimePoint result_finished,
                              FillProfileTimePoint execution_finished,
                              double metadata_ms,
                              const ProcessRssProfile& memory_profile) {
  const auto statement_id = fill_statement_id(query);
  const auto label = fill_profile_label();
  log_fill_operator_profile(timer, statement_id, label);
  LOG(INFO) << "NEUG_FILL_PROFILE statement_id=" << statement_id
            << " label=" << label << " phase=summary threads=" << num_threads
            << " materialized_rows=" << materialized_rows
            << " pipeline_ms="
            << fill_profile_elapsed_ms(pipeline_started, pipeline_finished)
            << " result_ms="
            << fill_profile_elapsed_ms(result_started, result_finished)
            << " metadata_ms=" << metadata_ms << " execution_ms="
            << fill_profile_elapsed_ms(execution_started, execution_finished)
            << " rss_start_bytes=" << memory_profile.start_bytes
            << " rss_peak_bytes=" << memory_profile.peak_bytes;
}

std::optional<int64_t> fill_writeback_time_ns(
    const execution::OprTimer& timer) {
  int64_t total = 0;
  bool found_writer = false;
  for (auto* node = &timer; node != nullptr; node = node->next()) {
    const auto& name = node->name();
    const bool writer =
        name == "BatchInsertVertexOpr" || name == "BatchInsertEdgeOpr" ||
        name == "FusedCreatorLikesFillOpr" ||
        name == "FusedTwoHopVertexPropertyFillOpr" ||
        name == "FusedBiReplyCountsFillOpr" ||
        name == "FusedBiKnowsInteractionFillOpr";
    const bool possible_uncovered_writer =
        name.starts_with("BatchInsert") || name.starts_with("BatchUpdate") ||
        name.starts_with("BatchDelete") || name == "UpdateVertexOpr" ||
        (name.starts_with("Fused") && name.ends_with("FillOpr"));
    if (possible_uncovered_writer && !writer) return std::nullopt;
    if (!writer) continue;
    found_writer = true;
    if (!node->fill_writeback_covered()) return std::nullopt;
    total += node->fill_writeback_ns();
  }
  return found_writer ? std::optional<int64_t>(total) : std::nullopt;
}

}  // namespace

std::vector<QueryProcessor::ExtendedIndexRef>
QueryProcessor::snapshot_extended_indexes() const {
  std::vector<ExtendedIndexRef> result;
  auto gopt = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  if (!gopt || !gopt->getClientContext()) {
    return result;
  }
  auto* client_context = gopt->getClientContext();
  auto* catalog = client_context->getCatalog();
  if (catalog == nullptr) {
    return result;
  }
  for (auto* entry :
       catalog->getExtendedIndexEntries(client_context->getTransaction())) {
    result.push_back({entry->getTableID(), entry->getName()});
  }
  return result;
}

void QueryProcessor::rollback_extended_indexes(
    const std::vector<ExtendedIndexRef>& indexes) const {
  if (indexes.empty()) {
    return;
  }
  auto gopt = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  if (!gopt || !gopt->getClientContext()) {
    return;
  }
  auto* client_context = gopt->getClientContext();
  auto* catalog = client_context->getCatalog();
  if (catalog == nullptr) {
    return;
  }
  for (const auto& index : indexes) {
    try {
      catalog->dropExtendedIndex(client_context->getTransaction(),
                                 index.table_id, index.entry_name);
    } catch (const std::exception& exception) {
      LOG(ERROR) << "Failed to roll back extended index " << index.entry_name
                 << ": " << exception.what();
    }
  }
}

void QueryProcessor::mark_created_extended_indexes_ready(
    const std::vector<ExtendedIndexRef>& indexes) const {
  if (indexes.empty()) {
    return;
  }
  auto gopt = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  if (!gopt || !gopt->getClientContext()) {
    return;
  }
  auto* catalog = gopt->getClientContext()->getCatalog();
  if (catalog == nullptr) {
    return;
  }
  for (const auto& index : indexes) {
    catalog->markExtendedIndexReady(index.entry_name);
  }
}

result<std::pair<AccessMode, std::shared_ptr<execution::CacheValue>>>
QueryProcessor::check_and_retrieve_pipeline(const std::string& query_string,
                                            const std::string& user_access_mode,
                                            int32_t& num_threads,
                                            std::vector<ExtendedIndexRef>*
                                                created_indexes) {
  const bool profile_fill =
      profile_fill_enabled() && is_fill_statement(query_string);
  const auto prepare_started = fill_profile_now(profile_fill);
  if (num_threads == 0) {
    num_threads = max_num_threads_;
  }
  if (num_threads > max_num_threads_) {
    num_threads = max_num_threads_;
  }
  if (num_threads < 1) {
    RETURN_ERROR(neug::Status(neug::StatusCode::ERR_INVALID_ARGUMENT,
                              "Number of threads must be greater than 0"));
  }

  auto access_mode = user_access_mode.empty()
                         ? planner_->analyzeMode(query_string)
                         : ParseAccessMode(user_access_mode);
  const bool track_created_indexes = is_fill_statement(query_string);
  auto before_indexes = track_created_indexes ? snapshot_extended_indexes()
                                              : std::vector<ExtendedIndexRef>{};
  auto cache_result = global_query_cache_->Get(g_.schema(), query_string);
  if (!cache_result) {
    auto after_indexes = track_created_indexes ? snapshot_extended_indexes()
                                               : std::vector<ExtendedIndexRef>{};
    std::unordered_set<std::string> before_names;
    for (const auto& index : before_indexes) {
      before_names.insert(index.entry_name);
    }
    std::vector<ExtendedIndexRef> leaked_indexes;
    for (const auto& index : after_indexes) {
      if (!before_names.contains(index.entry_name)) {
        leaked_indexes.push_back(index);
      }
    }
    rollback_extended_indexes(leaked_indexes);
    RETURN_ERROR(cache_result.error());
  }
  auto cache_value = std::move(cache_result.value());
  if (track_created_indexes && created_indexes != nullptr) {
    std::unordered_set<std::string> before_names;
    for (const auto& index : before_indexes) {
      before_names.insert(index.entry_name);
    }
    for (const auto& index : snapshot_extended_indexes()) {
      if (!before_names.contains(index.entry_name)) {
        created_indexes->push_back(index);
      }
    }
  }
  assert(cache_value);
  const auto& flags = cache_value->flags;
  if (is_read_only_) {
    if (flags.insert() || flags.update() || flags.schema() || flags.batch() ||
        flags.create_temp_table() || flags.checkpoint() ||
        flags.procedure_call()) {
      RETURN_ERROR(
          neug::Status(neug::StatusCode::ERR_INVALID_ARGUMENT,
                       "Write queries are not supported in read-only mode"));
    }
  }
  if (profile_fill) {
    log_fill_profile_phase(query_string, "prepare", prepare_started);
  }
  return std::make_pair(access_mode, cache_value);
}

// A FILL persists its source predicates as the index definition. Bound with
// parameters, that definition would keep $name placeholders: incremental
// maintenance cannot evaluate them, no specialized read can match them, and
// the values it materialized are not recorded. Bind the typed values into the
// statement text exactly as a parameterized read is specialized, so the stored
// definition is the concrete one that was materialized.
std::optional<execution::ParamsMap> QueryProcessor::typed_fill_parameters(
    const std::string& query_string, const rapidjson::Value& parameters,
    int32_t num_threads) {
  if (!parameters.IsObject() || parameters.ObjectEmpty() || !is_fill_statement(query_string))
    return std::nullopt;
  std::string source;
  try {
    const auto statements = parser::Parser::parseQuery(query_string);
    if (statements.size() != 1 ||
        statements.front()->getStatementType() != common::StatementType::COPY_FROM) return std::nullopt;
    source = statements.front()->constCast<parser::CopyFrom>().getFillSourceQuery();
  } catch (const std::exception&) {
    return std::nullopt;
  }
  if (source.empty()) return std::nullopt;
  // Only the source query carries parameters. Compiling it as a read types
  // them without registering the FILL definition.
  std::unique_lock<std::shared_mutex> lock(mutex_);
  auto active_planner = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  main::ScopedMetadata metadata_scope(active_planner ? active_planner->getMetadataManager() : nullptr);
  auto compiled = check_and_retrieve_pipeline(source, "read", num_threads, nullptr);
  if (!compiled) return std::nullopt;
  const auto& types = compiled.value().second->params_type;
  execution::ParamsMap typed;
  for (const auto& member : parameters.GetObject()) {
    const auto found = types.find(member.name.GetString());
    if (found == types.end()) return std::nullopt;
    typed.emplace(found->first, execution::Value::FromJson(member.value, found->second));
  }
  return typed;
}

result<QueryResult> QueryProcessor::execute(
    const std::string& query_string, const std::string& user_access_mode,
    const execution::ParamsMap& parameters, int32_t num_threads) {
  if (!parameters.empty() && is_fill_statement(query_string)) {
    if (const auto specialized = specialize_parameterized_read(query_string, parameters))
      return execute(*specialized, user_access_mode, execution::ParamsMap{}, num_threads);
  }
  const auto inferred_mode = planner_->analyzeMode(query_string);
  const auto requested_mode = user_access_mode.empty()
      ? inferred_mode : ParseAccessMode(user_access_mode);
  std::unique_lock<std::shared_mutex> write_lock(mutex_, std::defer_lock);
  std::shared_lock<std::shared_mutex> read_lock(mutex_, std::defer_lock);
  if (need_exclusive_lock(requested_mode) || need_exclusive_lock(inferred_mode)) write_lock.lock();
  else read_lock.lock();
  const bool source_indexes = fill_registry_ && fill_registry_->HasSourceIndexes();
  if (source_indexes && !write_lock.owns_lock()) {
    read_lock.unlock();
    write_lock.lock();
  }
  auto active_planner = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  main::ScopedMetadata metadata_scope(active_planner ? active_planner->getMetadataManager() : nullptr);
  if (source_indexes) {
    try {
      fill_registry_->RefreshSourceQueries(g_, snapshot_timestamp_, allocator_);
    } catch (...) {
      fill_registry_->InvalidateSourceQueries();
      global_query_cache_->clear(YAML::Node());
      if (!is_fill_recovery_query(query_string)) throw;
    }
  }


  std::vector<ExtendedIndexRef> created_indexes;
  GS_AUTO(access_mode_pipeline,
          check_and_retrieve_pipeline(query_string, user_access_mode,
                                      num_threads, &created_indexes));
  const auto original_cache_value = access_mode_pipeline.second;
  const auto* disable_rewrite = std::getenv("NEUG_DISABLE_INDEX_REWRITE");
  const auto* specialization_policy = std::getenv("NEUG_READ_SPECIALIZATION");
  const bool always_specialize = specialization_policy &&
      std::string_view(specialization_policy) == "always";
  if (!parameters.empty() && inferred_mode == AccessMode::kRead && access_mode_pipeline.first == AccessMode::kRead &&
      active_planner && !(disable_rewrite && std::string_view(disable_rewrite) == "1")) {
    auto& decision = last_read_specialization_decision();
    if (const auto remembered = decision.lookup(
            this, original_cache_value, query_string, parameters,
            global_query_cache_->version())) {
      if (*remembered) access_mode_pipeline.second = *remembered;
    } else if (!snapshot_extended_indexes().empty()) {
      if (const auto specialized = specialize_parameterized_read(query_string, parameters)) {
        auto compiled = check_and_retrieve_pipeline(
            *specialized, user_access_mode, num_threads, nullptr);
        // Use literal values only when they enable more index substitutions.
        if (compiled && compiled.value().first == AccessMode::kRead) {
          // [merge] S10: a selector-primed plan reads its FILL columns
          // explicitly and commits no implicit rewrites; it always wins.
          // [A4] A compile that contained a FILL rewrite failure is never
          // remembered: a later run retries the rewrite.
          const bool rewrite_contained =
              compiled.value().second->rewrite_contained ||
              access_mode_pipeline.second->rewrite_contained;
          if (always_specialize || compiled.value().second->primed ||
              compiled.value().second->index_rewrites >
                  access_mode_pipeline.second->index_rewrites) {
            access_mode_pipeline.second = compiled.value().second;
            if (!rewrite_contained)
              decision.remember(this, original_cache_value, query_string,
                              parameters, global_query_cache_->version(),
                              access_mode_pipeline.second);
          } else {
            if (!rewrite_contained)
              decision.remember(this, original_cache_value, query_string,
                              parameters, global_query_cache_->version(),
                              nullptr);
            VLOG(2) << "Kept parameterized read plan: literal plan commits "
                    << compiled.value().second->index_rewrites
                    << " index rewrites, parameterized "
                    << access_mode_pipeline.second->index_rewrites;
          }
        }
      }
    }
  }
  if (need_exclusive_lock(access_mode_pipeline.first)) {
    const bool profile_fill =
        profile_fill_enabled() && is_fill_statement(query_string);
    const auto lock_started = fill_profile_now(profile_fill);
    if (profile_fill) {
      log_fill_profile_phase(query_string, "lock_wait", lock_started);
    }
    return execute_internal(query_string, access_mode_pipeline.second,
                            access_mode_pipeline.first, parameters,
                            num_threads, created_indexes, true, true, nullptr, &original_cache_value->result_schema);
  } else {
    return execute_internal(query_string, access_mode_pipeline.second,
                            access_mode_pipeline.first, parameters,
                            num_threads, created_indexes, true, true, nullptr, &original_cache_value->result_schema);
  }
}

result<QueryResult> QueryProcessor::execute(const std::string& query_string,
                                            const std::string& user_access_mode,
                                            const rapidjson::Value& parameters,
                                            int32_t num_threads) {
  if (auto typed = typed_fill_parameters(query_string, parameters, num_threads))
    return execute(query_string, user_access_mode, *typed, num_threads);
  const auto inferred_mode = planner_->analyzeMode(query_string);
  const auto requested_mode = user_access_mode.empty()
      ? inferred_mode : ParseAccessMode(user_access_mode);
  std::unique_lock<std::shared_mutex> write_lock(mutex_, std::defer_lock);
  std::shared_lock<std::shared_mutex> read_lock(mutex_, std::defer_lock);
  if (need_exclusive_lock(requested_mode) || need_exclusive_lock(inferred_mode)) write_lock.lock();
  else read_lock.lock();
  const bool source_indexes = fill_registry_ && fill_registry_->HasSourceIndexes();
  if (source_indexes && !write_lock.owns_lock()) {
    read_lock.unlock();
    write_lock.lock();
  }
  auto active_planner = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  main::ScopedMetadata metadata_scope(active_planner ? active_planner->getMetadataManager() : nullptr);
  if (source_indexes) {
    try {
      fill_registry_->RefreshSourceQueries(g_, snapshot_timestamp_, allocator_);
    } catch (...) {
      fill_registry_->InvalidateSourceQueries();
      global_query_cache_->clear(YAML::Node());
      if (!is_fill_recovery_query(query_string)) throw;
    }
  }


  std::vector<ExtendedIndexRef> created_indexes;
  GS_AUTO(access_mode_pipeline,
          check_and_retrieve_pipeline(query_string, user_access_mode,
                                      num_threads, &created_indexes));
  const auto& param_types = access_mode_pipeline.second->params_type;
  execution::ParamsMap params_map;
  if (parameters.IsObject()) {
    for (const auto& member : parameters.GetObject()) {
      std::string key = member.name.GetString();
      auto iter = param_types.find(key);
      if (iter == param_types.end()) {
        RETURN_ERROR(neug::Status(neug::StatusCode::ERR_INVALID_ARGUMENT,
                                  "Unexpected parameter: " + key));
      }
      params_map.emplace(
          key, execution::Value::FromJson(member.value, iter->second));
    }
  }
  const auto original_cache_value = access_mode_pipeline.second;
  const auto* disable_rewrite = std::getenv("NEUG_DISABLE_INDEX_REWRITE");
  const auto* specialization_policy = std::getenv("NEUG_READ_SPECIALIZATION");
  const bool always_specialize = specialization_policy &&
      std::string_view(specialization_policy) == "always";
  if (!params_map.empty() && inferred_mode == AccessMode::kRead && access_mode_pipeline.first == AccessMode::kRead &&
      active_planner && !(disable_rewrite && std::string_view(disable_rewrite) == "1")) {
    auto& decision = last_read_specialization_decision();
    if (const auto remembered = decision.lookup(
            this, original_cache_value, query_string, params_map,
            global_query_cache_->version())) {
      if (*remembered) access_mode_pipeline.second = *remembered;
    } else if (!snapshot_extended_indexes().empty()) {
      if (const auto specialized = specialize_parameterized_read(query_string, params_map)) {
        auto compiled = check_and_retrieve_pipeline(
            *specialized, user_access_mode, num_threads, nullptr);
        // Use literal values only when they enable more index substitutions.
        if (compiled && compiled.value().first == AccessMode::kRead) {
          // [merge] S10: a selector-primed plan reads its FILL columns
          // explicitly and commits no implicit rewrites; it always wins.
          // [A4] A compile that contained a FILL rewrite failure is never
          // remembered: a later run retries the rewrite.
          const bool rewrite_contained =
              compiled.value().second->rewrite_contained ||
              access_mode_pipeline.second->rewrite_contained;
          if (always_specialize || compiled.value().second->primed ||
              compiled.value().second->index_rewrites >
                  access_mode_pipeline.second->index_rewrites) {
            access_mode_pipeline.second = compiled.value().second;
            if (!rewrite_contained)
              decision.remember(this, original_cache_value, query_string,
                              params_map, global_query_cache_->version(),
                              access_mode_pipeline.second);
          } else {
            if (!rewrite_contained)
              decision.remember(this, original_cache_value, query_string,
                              params_map, global_query_cache_->version(),
                              nullptr);
            VLOG(2) << "Kept parameterized read plan: literal plan commits "
                    << compiled.value().second->index_rewrites
                    << " index rewrites, parameterized "
                    << access_mode_pipeline.second->index_rewrites;
          }
        }
      }
    }
  }
  if (need_exclusive_lock(access_mode_pipeline.first)) {
    const bool profile_fill =
        profile_fill_enabled() && is_fill_statement(query_string);
    const auto lock_started = fill_profile_now(profile_fill);
    if (profile_fill) {
      log_fill_profile_phase(query_string, "lock_wait", lock_started);
    }
    return execute_internal(query_string, access_mode_pipeline.second,
                            access_mode_pipeline.first, params_map,
                            num_threads, created_indexes, true, true, nullptr, &original_cache_value->result_schema);
  } else {
    return execute_internal(query_string, access_mode_pipeline.second,
                            access_mode_pipeline.first, params_map,
                            num_threads, created_indexes, true, true, nullptr, &original_cache_value->result_schema);
  }
}

// The concurrency control is done outside this function.
result<QueryResult> QueryProcessor::execute_internal(
    const std::string& query_string,
    std::shared_ptr<execution::CacheValue> cache_value, AccessMode access_mode,
    const execution::ParamsMap& parameters, int32_t num_threads,
    const std::vector<ExtendedIndexRef>& created_indexes,
    bool finalize_execution, bool enable_fill_maintenance,
    bool* /*empty_fill_materialization: unused since selection 314d20e3 keeps empty FILLs*/,
    const neug::MetaDatas* original_result_schema) {
  auto active_planner = std::dynamic_pointer_cast<GOptPlanner>(planner_);
  main::ScopedMetadata metadata_scope(active_planner ? active_planner->getMetadataManager() : nullptr);

  const bool fill_statement = is_fill_statement(query_string);
  // NEUG_PROFILE_QUERY=1 logs the same per-operator profile for any statement
  // (diagnostics only: compare runtime operator rows with cost estimates).
  const auto* profile_query = std::getenv("NEUG_PROFILE_QUERY");
  const bool profile_fill = (fill_statement && profile_fill_enabled()) ||
      (profile_query != nullptr && std::string_view(profile_query) == "1");
  const char* writeback_env = std::getenv("NEUG_INC_WRITEBACK_PROFILE");
  const bool capture_fill_writeback = fill_statement && writeback_env != nullptr &&
                                      std::string_view(writeback_env) == "1";
  const auto execution_started = fill_profile_now(profile_fill);
  ProcessRssSampler memory_sampler(profile_fill);
  StorageAPUpdateInterface graph(
      g_, snapshot_timestamp_, allocator_, enable_fill_maintenance ? fill_registry_ : nullptr,
      fill_registry_);
  std::unique_ptr<EmbeddedTransaction> mutation;
  const auto& flags = cache_value->flags;
  // An idempotent schema-only operation (e.g. ADD IF NOT EXISTS) must not
  // rebuild every FILL maintainer when its schema is unchanged. Exclude all
  // operations with data/catalog side effects from this no-op test.
  const bool check_schema_noop = flags.schema() && !flags.insert() &&
      !flags.update() && !flags.batch() && !flags.cardinality_changed() &&
      !flags.properties_changed() && !flags.extended_index_changed() &&
      !flags.create_temp_table() && !flags.procedure_call();
  const std::string schema_before = check_schema_noop
      ? YAML::Dump(g_.schema().to_yaml().value()) : std::string{};
  if (!fill_statement && !flags.schema() && !flags.batch() &&
      (flags.insert() || flags.update())) {
    mutation = std::make_unique<EmbeddedTransaction>(
        g_, allocator_, global_query_cache_,
        enable_fill_maintenance ? fill_registry_ : nullptr, snapshot_timestamp_);
    graph.UseTransaction(&mutation->transaction);
  }

  std::unique_ptr<execution::OprTimer> timer_ptr =
      (profile_fill || capture_fill_writeback)
          ? std::make_unique<execution::OprTimer>() : nullptr;
  execution::ParamsMap execution_parameters = parameters;
  execution_parameters.insert_or_assign(
      execution::kInternalNumThreadsParam, execution::Value::INT32(num_threads));
  execution_parameters.insert_or_assign(
      execution::kInternalEnableFillRootLookupParam,
      execution::Value::BOOLEAN(fill_statement));
  execution_parameters.insert_or_assign(
      execution::kInternalEnableFillIntersectParallelParam,
      execution::Value::BOOLEAN(fill_statement));
  execution_parameters.insert_or_assign(
      execution::kInternalEnableFillScanParallelParam,
      execution::Value::BOOLEAN(fill_statement));
  execution_parameters.insert_or_assign(
      execution::kInternalEnableFillGroupByParallelParam,
      execution::Value::BOOLEAN(fill_statement));
  execution_parameters.insert_or_assign(
      execution::kInternalEnableWeightedShortestProcedureParam,
      execution::Value::BOOLEAN(enable_weighted_shortest_procedure_));
  const auto pipeline_started = fill_profile_now(profile_fill);
  // Measure only execution of the already-compiled physical pipeline. Keep
  // this boundary inside QueryProcessor so callers do not accidentally include
  // parsing/planning, lock acquisition, result serialization, or metadata
  // refresh in an execution benchmark.
  const auto execution_start = std::chrono::steady_clock::now();
  auto ctx_res = cache_value->pipeline.Execute(
      graph, execution::Context(), execution_parameters, timer_ptr.get());
  const auto pipeline_finished = fill_profile_now(profile_fill);
  const auto execution_time_ns =
      std::chrono::duration_cast<std::chrono::nanoseconds>(
          std::chrono::steady_clock::now() - execution_start)
          .count();
  if (!ctx_res) {
    LOG(ERROR) << "Error in executing query: " << query_string
               << ", error code: " << ctx_res.error().error_code()
               << ", message: " << ctx_res.error().error_message();
    rollback_extended_indexes(created_indexes);
    global_query_cache_->Erase(query_string);
    if (fill_registry_) {
      // Restore maintainers for the catalog state that remains after rollback.
      fill_registry_->Rebuild();
    }
    RETURN_ERROR(ctx_res.error());
  }
  // The FILL materialization has completed: entries created while binding
  // this statement become usable (rewrite + incremental maintenance). An
  // interrupted build never reaches this point and is dropped on reopen.
  mark_created_extended_indexes_ready(created_indexes);

  const auto materialized_rows = ctx_res.value().row_num();

  const auto result_started = fill_profile_now(profile_fill);
  google::protobuf::Arena arena;
  // Create a QueryResponse message on the arena to hold the results.
  neug::QueryResponse* response =
      google::protobuf::Arena::CreateMessage<neug::QueryResponse>(&arena);
  if (fill_statement) {
    // An empty result is a successfully built index. Its catalog entry also
    // owns maintenance subscriptions, which must see the first future match.
    // Rewrite cost decisions must not discard that persistent definition.
    // FILL is a materialization command. Its pipeline output has already been
    // consumed by the final batch-write operator, so returning and serializing
    // the complete source rows only extends their lifetime and duplicates a
    // potentially large result. A successful FILL follows the existing DDL/DML
    // convention and returns an empty QueryResult.
    ctx_res.value().clear();
    response->set_row_count(0);
  } else {
    neug::execution::Sink::sink_results(ctx_res.value(), graph, response);
    response->mutable_schema()->CopyFrom(original_result_schema ? *original_result_schema : cache_value->result_schema);
  }
  QueryResult ret = QueryResult::From(response->SerializeAsString());
  const auto result_finished = fill_profile_now(profile_fill);
  ret.set_execution_time_ns(execution_time_ns);
  if (capture_fill_writeback) {
    auto writeback_ns = fill_writeback_time_ns(*timer_ptr);
    if (writeback_ns && (*writeback_ns < 0 || *writeback_ns > execution_time_ns))
      writeback_ns.reset();
    ret.set_fill_writeback_time_ns(writeback_ns);
  }
  ret.execution_plan_ = cache_value->execution_plan;

  if (mutation && !mutation->transaction.Commit())
    RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                        "Embedded statement commit failed"));

  if (!finalize_execution) {
    if (profile_fill) {
      const auto execution_finished = FillProfileClock::now();
      const auto memory_profile = memory_sampler.Finish();
      log_fill_profile_summary(
          *timer_ptr, query_string, num_threads, materialized_rows,
          execution_started, pipeline_started, pipeline_finished,
          result_started, result_finished, execution_finished, 0.0,
          memory_profile);
    }
    return ret;
  }

  const auto metadata_started = fill_profile_now(profile_fill);
  try {
    const bool schema_noop = check_schema_noop &&
        schema_before == YAML::Dump(g_.schema().to_yaml().value());
    if (!schema_noop)
      update_compiler_meta_if_needed(cache_value->flags, access_mode,
                                    /*single_statement=*/true);
  } catch (const std::exception& error) {
    // A materialization is not usable until its maintenance contract has
    // registered. Do not leave a READY rewrite entry after registration fails.
    if (!created_indexes.empty()) {
      rollback_extended_indexes(created_indexes);
      global_query_cache_->Erase(query_string);
      if (fill_registry_) fill_registry_->Rebuild();
    }
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT, error.what()));
  }
  if (profile_fill) {
    const auto metadata_finished = FillProfileClock::now();
    const auto memory_profile = memory_sampler.Finish();
    log_fill_profile_summary(
        *timer_ptr, query_string, num_threads, materialized_rows,
        execution_started, pipeline_started, pipeline_finished, result_started,
        result_finished, metadata_finished,
        fill_profile_elapsed_ms(metadata_started, metadata_finished),
        memory_profile);
  }
  return ret;
}

result<std::vector<ParallelFillExecution>>
QueryProcessor::execute_parallel_node_fills(
    const std::vector<std::string>& query_strings, size_t worker_count,
    int32_t threads_per_fill, bool profile_memory) {
  if (query_strings.empty()) {
    return std::vector<ParallelFillExecution>{};
  }
  if (worker_count == 0) {
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Parallel FILL worker count must be positive."));
  }
  if (threads_per_fill != 1) {
    RETURN_ERROR(Status(
        StatusCode::ERR_INVALID_ARGUMENT,
        "Parallel node FILL currently requires one execution thread per "
        "FILL to avoid nested oversubscription."));
  }

  struct PreparedFill {
    std::string query;
    std::shared_ptr<execution::CacheValue> cache_value;
    AccessMode access_mode;
    int32_t num_threads;
    std::vector<std::string> target_keys;
    std::vector<ExtendedIndexRef> created_indexes;
  };

  // Hold the normal write lock for the entire prepare/execute interval. Other
  // connections cannot observe catalog entries or partially populated columns
  // while this experimental batch is running.
  std::unique_lock<std::shared_mutex> lock(mutex_);
  std::vector<PreparedFill> prepared;
  prepared.reserve(query_strings.size());
  auto rollback_prepared = [&] {
    for (const auto& item : prepared) {
      rollback_extended_indexes(item.created_indexes);
      global_query_cache_->Erase(item.query);
    }
  };
  for (const auto& query : query_strings) {
    std::vector<ExtendedIndexRef> created_indexes;
    auto num_threads = threads_per_fill;
    auto prepared_pipeline = check_and_retrieve_pipeline(query, "update", num_threads, &created_indexes);
    if (!prepared_pipeline) {
      rollback_prepared();
      RETURN_ERROR(prepared_pipeline.error());
    }
    auto access_mode_pipeline = std::move(prepared_pipeline.value());
    auto target = access_mode_pipeline.second->pipeline.GetParallelFillTarget();
    if (!target.has_value()) {
      rollback_extended_indexes(created_indexes);
      global_query_cache_->Erase(query);
      rollback_prepared();
      RETURN_ERROR(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Parallel node FILL accepts only node-property FILL statements; "
          "schema, relationship and edge-creation statements must remain "
          "serial."));
    }
    std::vector<std::string> target_keys;
    target_keys.reserve(target->property_names.size());
    for (const auto& property_name : target->property_names) {
      auto target_key = std::to_string(target->table_id);
      target_key.push_back('\0');
      target_key.append(property_name);
      target_keys.push_back(std::move(target_key));
    }
    prepared.push_back(PreparedFill{query, std::move(access_mode_pipeline.second),
                                    access_mode_pipeline.first, num_threads,
                                    std::move(target_keys),
                                    std::move(created_indexes)});
  }

  // Assign conflicting target columns to later waves. Independent FILLs stay
  // in the same wave, while writes to the same property retain input order.
  std::vector<std::vector<size_t>> waves;
  std::unordered_map<std::string, size_t> last_wave_by_target;
  for (size_t index = 0; index < prepared.size(); ++index) {
    size_t wave_index = 0;
    for (const auto& target_key : prepared[index].target_keys) {
      auto it = last_wave_by_target.find(target_key);
      if (it != last_wave_by_target.end()) {
        wave_index = std::max(wave_index, it->second + 1);
      }
    }
    if (waves.size() <= wave_index) {
      waves.resize(wave_index + 1);
    }
    waves[wave_index].push_back(index);
    for (const auto& target_key : prepared[index].target_keys) {
      last_wave_by_target[target_key] = wave_index;
    }
  }

  std::mutex error_mutex;
  std::optional<Status> first_error;
  std::vector<std::optional<ParallelFillExecution>> executions(
      prepared.size());
  const auto batch_worker_count = std::min(
      worker_count, static_cast<size_t>(std::max(max_num_threads_, 1)));
  for (const auto& wave : waves) {
    std::atomic<size_t> next_task{0};
    const auto actual_workers = std::min(batch_worker_count, wave.size());
    std::vector<std::thread> workers;
    workers.reserve(actual_workers);
    for (size_t worker = 0; worker < actual_workers; ++worker) {
      workers.emplace_back([&]() {
        while (true) {
          const auto wave_offset =
              next_task.fetch_add(1, std::memory_order_relaxed);
          if (wave_offset >= wave.size()) {
            return;
          }
          const auto index = wave[wave_offset];
          ProcessRssSampler memory_sampler(profile_memory);
          const auto start = std::chrono::steady_clock::now();
          auto query_result = execute_internal(
              prepared[index].query, prepared[index].cache_value,
              prepared[index].access_mode, {}, prepared[index].num_threads,
              prepared[index].created_indexes, false /* finalize_execution */,
              true /* enable_fill_maintenance */);
          const auto finish = std::chrono::steady_clock::now();
          const auto memory_profile = memory_sampler.Finish();
          if (!query_result) {
            std::lock_guard<std::mutex> error_lock(error_mutex);
            if (!first_error.has_value()) {
              first_error = Status(
                  query_result.error().error_code(),
                  "Parallel FILL statement " + std::to_string(index + 1) +
                      " failed: " + query_result.error().error_message());
            }
            continue;
          }
          executions[index].emplace(ParallelFillExecution{
              std::move(query_result.value()),
              std::chrono::duration<double, std::milli>(finish - start)
                  .count(),
              memory_profile.start_bytes, memory_profile.peak_bytes});
        }
      });
    }
    for (auto& worker : workers) {
      worker.join();
    }
    if (first_error.has_value()) {
      break;
    }
  }

  for (size_t index = 0; index < prepared.size(); ++index) {
    if (!executions[index].has_value()) {
      rollback_extended_indexes(prepared[index].created_indexes);
      global_query_cache_->Erase(prepared[index].query);
    }
  }

  // Every statement has the same node-FILL execution flags. Refresh compiler
  // statistics and invalidate plans once for the completed batch instead of
  // repeating this graph-wide work after every individual FILL.
  update_compiler_meta_if_needed(prepared.back().cache_value->flags,
                                 prepared.back().access_mode);
  if (first_error.has_value()) {
    RETURN_ERROR(std::move(*first_error));
  }

  std::vector<ParallelFillExecution> result;
  result.reserve(executions.size());
  for (auto& execution : executions) {
    if (!execution.has_value()) {
      RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                          "Parallel FILL completed without a result."));
    }
    result.push_back(std::move(*execution));
  }
  return result;
}

result<std::vector<ParallelIndexExecution>>
QueryProcessor::execute_parallel_index_tasks(
    const std::vector<ParallelIndexTask>& tasks, size_t worker_count,
    int32_t threads_per_task, bool profile_memory, int32_t resource_capacity,
    int32_t thread_capacity, uint64_t memory_capacity_bytes,
    uint64_t min_available_memory_bytes) {
  if (tasks.empty()) {
    return std::vector<ParallelIndexExecution>{};
  }
  if (worker_count == 0) {
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Parallel index worker count must be positive."));
  }
  if (threads_per_task <= 0) {
    RETURN_ERROR(Status(
        StatusCode::ERR_INVALID_ARGUMENT,
        "Parallel index tasks require a positive default thread count."));
  }
  if (resource_capacity < 0) {
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Parallel index resource capacity cannot be negative."));
  }
  if (thread_capacity < 0) {
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Parallel index thread capacity cannot be negative."));
  }
  for (size_t index = 0; index < tasks.size(); ++index) {
    if (tasks[index].priority < 0 || tasks[index].resource_units < 0) {
      RETURN_ERROR(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Parallel index task priority and resource units cannot be negative: " +
              std::to_string(index + 1) + "."));
    }
    if (resource_capacity > 0 &&
        tasks[index].resource_units > resource_capacity) {
      RETURN_ERROR(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Parallel index task resource units exceed batch capacity: " +
              std::to_string(index + 1) + "."));
    }
    if (memory_capacity_bytes > 0 &&
        tasks[index].memory_reservation_bytes > memory_capacity_bytes) {
      RETURN_ERROR(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Parallel index task memory reservation exceeds batch capacity: " +
              std::to_string(index + 1) + "."));
    }
  }

  std::vector<std::vector<size_t>> dependents(tasks.size());
  std::vector<size_t> remaining_dependencies(tasks.size(), 0);
  for (size_t index = 0; index < tasks.size(); ++index) {
    for (const auto dependency : tasks[index].dependencies) {
      if (dependency >= tasks.size() || dependency == index) {
        RETURN_ERROR(Status(
            StatusCode::ERR_INVALID_ARGUMENT,
            "Invalid dependency for parallel index task " +
                std::to_string(index + 1) + "."));
      }
      dependents[dependency].push_back(index);
      ++remaining_dependencies[index];
    }
  }

  // Reject cyclic plans before compiling or mutating anything.
  auto cycle_check_dependencies = remaining_dependencies;
  std::deque<size_t> cycle_check_ready;
  for (size_t index = 0; index < tasks.size(); ++index) {
    if (cycle_check_dependencies[index] == 0) {
      cycle_check_ready.push_back(index);
    }
  }
  size_t cycle_check_count = 0;
  while (!cycle_check_ready.empty()) {
    const auto index = cycle_check_ready.front();
    cycle_check_ready.pop_front();
    ++cycle_check_count;
    for (const auto dependent : dependents[index]) {
      if (--cycle_check_dependencies[dependent] == 0) {
        cycle_check_ready.push_back(dependent);
      }
    }
  }
  if (cycle_check_count != tasks.size()) {
    RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Parallel index task dependencies contain a cycle."));
  }

  struct PreparedTask {
    std::string name;
    std::string query;
    std::shared_ptr<execution::CacheValue> cache_value;
    AccessMode access_mode;
    int32_t num_threads;
    std::vector<ExtendedIndexRef> created_indexes;
  };

  // Compile the complete DAG under the normal write lock, then execute only
  // the dependencies explicitly supplied by the experimental index plan.
  std::unique_lock<std::shared_mutex> lock(mutex_);
  std::vector<PreparedTask> prepared;
  prepared.reserve(tasks.size());
  auto rollback_prepared = [&] {
    for (const auto& item : prepared) {
      rollback_extended_indexes(item.created_indexes);
      global_query_cache_->Erase(item.query);
    }
  };
  for (const auto& task : tasks) {
    auto num_threads =
        task.num_threads > 0 ? task.num_threads : threads_per_task;
    std::vector<ExtendedIndexRef> created_indexes;
    auto prepared_pipeline = check_and_retrieve_pipeline(task.query, task.access_mode, num_threads, &created_indexes);
    if (!prepared_pipeline) {
      rollback_prepared();
      RETURN_ERROR(prepared_pipeline.error());
    }
    auto access_mode_pipeline = std::move(prepared_pipeline.value());
    if (!need_exclusive_lock(access_mode_pipeline.first)) {
      rollback_extended_indexes(created_indexes);
      global_query_cache_->Erase(task.query);
      rollback_prepared();
      RETURN_ERROR(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Parallel index DAG accepts only write or schema tasks."));
    }
    prepared.push_back(PreparedTask{
        task.name, task.query, std::move(access_mode_pipeline.second),
        access_mode_pipeline.first, num_threads, std::move(created_indexes)});
  }
  if (thread_capacity > 0) {
    for (size_t index = 0; index < prepared.size(); ++index) {
      if (prepared[index].num_threads > thread_capacity) {
        rollback_prepared();
        RETURN_ERROR(Status(
            StatusCode::ERR_INVALID_ARGUMENT,
            "Parallel index task threads exceed batch capacity: " +
                std::to_string(index + 1) + "."));
      }
    }
  }

  std::deque<size_t> ready;
  for (size_t index = 0; index < tasks.size(); ++index) {
    if (remaining_dependencies[index] == 0) {
      ready.push_back(index);
    }
  }

  std::mutex schedule_mutex;
  std::condition_variable schedule_cv;
  std::optional<Status> first_error;
  size_t completed = 0;
  size_t active_tasks = 0;
  int32_t active_resource_units = 0;
  int32_t active_threads = 0;
  uint64_t active_memory_reservation_bytes = 0;
  std::unordered_set<std::string> active_exclusive_groups;
  std::vector<uint8_t> active_task_flags(tasks.size(), 0);
  bool stop = false;
  std::vector<std::optional<ParallelIndexExecution>> executions(tasks.size());
  const auto actual_workers = std::min(
      {worker_count, tasks.size(),
       static_cast<size_t>(std::max(max_num_threads_, 1))});
  std::vector<std::thread> workers;
  workers.reserve(actual_workers);
  for (size_t worker = 0; worker < actual_workers; ++worker) {
    workers.emplace_back([&]() {
      while (true) {
        size_t index = 0;
        {
          std::unique_lock<std::mutex> schedule_lock(schedule_mutex);
          auto can_run = [&](size_t candidate,
                             uint64_t available_memory_bytes) {
            const auto& task = tasks[candidate];
            int32_t future_threads = 0;
            uint64_t future_memory_reservation_bytes = 0;
            for (size_t future = 0; future < tasks.size(); ++future) {
              if (tasks[future].priority <= task.priority ||
                  remaining_dependencies[future] != 1) {
                continue;
              }
              const bool waits_for_active_task =
                  std::any_of(tasks[future].dependencies.begin(),
                              tasks[future].dependencies.end(),
                              [&](size_t dependency) {
                                return active_task_flags[dependency] != 0;
                              });
              if (!waits_for_active_task) {
                continue;
              }
              future_threads += prepared[future].num_threads;
              future_memory_reservation_bytes +=
                  tasks[future].memory_reservation_bytes;
            }
            const bool capacity_available =
                resource_capacity == 0 || task.resource_units == 0 ||
                active_resource_units + task.resource_units <=
                    resource_capacity;
            const bool group_available =
                task.exclusive_group.empty() ||
                active_exclusive_groups.find(task.exclusive_group) ==
                    active_exclusive_groups.end();
            const bool threads_available =
                thread_capacity == 0 ||
                active_threads + prepared[candidate].num_threads +
                        future_threads <=
                    thread_capacity;
            const bool reservation_available =
                memory_capacity_bytes == 0 ||
                active_memory_reservation_bytes +
                        task.memory_reservation_bytes +
                        future_memory_reservation_bytes <=
                    memory_capacity_bytes;
            const bool live_memory_available =
                min_available_memory_bytes == 0 ||
                task.memory_reservation_bytes == 0 ||
                available_memory_bytes == 0 ||
                available_memory_bytes >=
                    min_available_memory_bytes +
                        task.memory_reservation_bytes +
                        future_memory_reservation_bytes;
            return capacity_available && group_available &&
                   threads_available && reservation_available &&
                   live_memory_available;
          };
          auto select_ready = [&]() {
            const auto available_memory_bytes =
                min_available_memory_bytes == 0
                    ? 0
                    : read_available_memory_bytes();
            auto selected = ready.end();
            for (auto candidate = ready.begin(); candidate != ready.end();
                 ++candidate) {
              if (!can_run(*candidate, available_memory_bytes)) {
                continue;
              }
              if (selected == ready.end() ||
                  tasks[*candidate].priority > tasks[*selected].priority) {
                selected = candidate;
              }
            }
            return selected;
          };
          schedule_cv.wait(schedule_lock, [&]() {
            return stop || completed == tasks.size() ||
                   select_ready() != ready.end() ||
                   (active_tasks == 0 && !ready.empty());
          });
          if (stop || completed == tasks.size()) {
            return;
          }
          const auto selected = select_ready();
          if (selected == ready.end()) {
            if (!first_error.has_value()) {
              first_error = Status(
                  StatusCode::ERR_INVALID_ARGUMENT,
                  "No ready parallel index task fits the configured thread "
                  "and memory admission limits.");
            }
            stop = true;
            schedule_lock.unlock();
            schedule_cv.notify_all();
            return;
          }
          index = *selected;
          ready.erase(selected);
          ++active_tasks;
          active_task_flags[index] = 1;
          active_resource_units += tasks[index].resource_units;
          active_threads += prepared[index].num_threads;
          active_memory_reservation_bytes +=
              tasks[index].memory_reservation_bytes;
          if (!tasks[index].exclusive_group.empty()) {
            active_exclusive_groups.insert(tasks[index].exclusive_group);
          }
        }

        LOG(INFO) << "Parallel index task " << (index + 1) << "/"
                  << prepared.size() << " started: " << prepared[index].name
                  << ", threads=" << prepared[index].num_threads
                  << ", priority=" << tasks[index].priority
                  << ", resource_units=" << tasks[index].resource_units
                  << ", memory_reservation_bytes="
                  << tasks[index].memory_reservation_bytes
                  << ", exclusive_group=" << tasks[index].exclusive_group;
        ProcessRssSampler memory_sampler(profile_memory);
        const auto start = std::chrono::steady_clock::now();
        auto query_result = execute_internal(
            prepared[index].query, prepared[index].cache_value,
            prepared[index].access_mode, {}, prepared[index].num_threads,
            prepared[index].created_indexes, false /* finalize_execution */,
            true /* enable_fill_maintenance */);
        const auto finish = std::chrono::steady_clock::now();
        const auto memory_profile = memory_sampler.Finish();
        const auto elapsed_ms =
            std::chrono::duration<double, std::milli>(finish - start).count();

        {
          std::lock_guard<std::mutex> schedule_lock(schedule_mutex);
          --active_tasks;
          active_task_flags[index] = 0;
          active_resource_units -= tasks[index].resource_units;
          active_threads -= prepared[index].num_threads;
          active_memory_reservation_bytes -=
              tasks[index].memory_reservation_bytes;
          if (!tasks[index].exclusive_group.empty()) {
            active_exclusive_groups.erase(tasks[index].exclusive_group);
          }
          if (!query_result) {
            if (!first_error.has_value()) {
              first_error = Status(
                  query_result.error().error_code(),
                  "Parallel index task " + std::to_string(index + 1) +
                      " failed: " + query_result.error().error_message());
            }
            stop = true;
          } else {
            executions[index].emplace(ParallelIndexExecution{
                std::move(query_result.value()), elapsed_ms,
                memory_profile.start_bytes, memory_profile.peak_bytes});
            ++completed;
            for (const auto dependent : dependents[index]) {
              if (--remaining_dependencies[dependent] == 0) {
                ready.push_back(dependent);
              }
            }
          }
        }
        if (query_result) {
          LOG(INFO) << "Parallel index task finished: "
                    << prepared[index].name << ", elapsed_ms=" << elapsed_ms;
        } else {
          LOG(ERROR) << "Parallel index task failed: " << prepared[index].name
                     << ", elapsed_ms=" << elapsed_ms
                     << ", error=" << query_result.error().ToString();
        }
        schedule_cv.notify_all();
      }
    });
  }
  schedule_cv.notify_all();
  for (auto& worker : workers) {
    worker.join();
  }

  for (size_t index = 0; index < prepared.size(); ++index) {
    if (!executions[index].has_value()) {
      rollback_extended_indexes(prepared[index].created_indexes);
      global_query_cache_->Erase(prepared[index].query);
    }
  }

  // Merge mutation effects across the complete DAG and refresh each form of
  // compiler metadata at most once. In particular, property-only FILLs must
  // not trigger a graph-wide cardinality scan.
  physical::ExecutionFlag merged_flags;
  for (const auto& task : prepared) {
    const auto& flags = task.cache_value->flags;
    merged_flags.set_schema(merged_flags.schema() || flags.schema());
    merged_flags.set_create_temp_table(merged_flags.create_temp_table() ||
                                       flags.create_temp_table());
    merged_flags.set_cardinality_changed(
        merged_flags.cardinality_changed() || flags.cardinality_changed());
    merged_flags.set_properties_changed(merged_flags.properties_changed() ||
                                        flags.properties_changed());
    merged_flags.set_extended_index_changed(
        merged_flags.extended_index_changed() ||
        flags.extended_index_changed());
  }
  update_compiler_meta_if_needed(merged_flags, AccessMode::kUpdate);
  if (first_error.has_value()) {
    RETURN_ERROR(std::move(*first_error));
  }

  std::vector<ParallelIndexExecution> result;
  result.reserve(executions.size());
  for (auto& execution : executions) {
    if (!execution.has_value()) {
      RETURN_ERROR(Status(StatusCode::ERR_INTERNAL_ERROR,
                          "Parallel index DAG completed without a result."));
    }
    result.push_back(std::move(*execution));
  }
  return result;
}

bool QueryProcessor::need_exclusive_lock(AccessMode access_mode) {
  if (access_mode == AccessMode::kRead) {
    return false;
  }
  return true;  // For Insert and Update operations
}

void QueryProcessor::update_compiler_meta_if_needed(
    const physical::ExecutionFlag& flags, AccessMode mode,
    bool single_statement) {
  const bool schema_changed = flags.schema() || flags.create_temp_table() ||
                              flags.procedure_call() ||
                              flags.extended_index_changed() ||
                              mode == AccessMode::kSchema;
  const bool invalidate_cache =
      schema_changed || flags.cardinality_changed() ||
      flags.properties_changed() || flags.extended_index_changed();
  if (!invalidate_cache) {
    return;
  }
  YAML::Node schema_yaml;
  std::string statistics_json;
  if (schema_changed) {
    schema_yaml = g_.schema().to_planner_yaml().value();
  }
  // Degree observations refer to typed table identities. Rebuild them after
  // schema/FILL catalog changes too, including creation of an empty relation.
  // Scalar property writes do not affect this source-graph-only synopsis.
  if (flags.cardinality_changed() || schema_changed) {
    statistics_json = g_.get_statistics_json(
        EffectiveDegreeStatisticsLimits(degree_statistics_limits_));
  }
  global_query_cache_->clear(schema_yaml, statistics_json);

  // Rebuild immediately after DDL that may create or remove FILL indexes.
  // FILL COPY_FROM reports extended_index_changed(); delete plans deliberately
  // use cached lookup to avoid catalog-lock re-entry and therefore cannot be
  // responsible for lazy population.
  if (fill_registry_ &&
      (schema_changed || flags.extended_index_changed())) {
    // There is no general source-data epoch in the maintenance registry.
    // Only this explicit no-DML schema barrier can reuse a clean source
    // initialization certificate. FILL/COPY, procedures, transactions and
    // all ordinary failure/reopen Rebuild paths retain full invalidation.
    // Only execute_internal's single-statement completion supplies the full
    // flags. Merged parallel-DAG flags intentionally omit individual effects.
    // Connection::Query defaults to update mode even for pure schema DDL, so
    // the caller's requested access mode cannot establish this proof.
    const bool pure_schema_ddl =
        single_statement && flags.schema() &&
        !flags.insert() && !flags.update() && !flags.batch() &&
        !flags.create_temp_table() && !flags.procedure_call() &&
        !flags.checkpoint() && !flags.cardinality_changed() &&
        !flags.properties_changed() && !flags.extended_index_changed();
    if (pure_schema_ddl)
      fill_registry_->RebuildPreservingCleanSourceInitialization();
    else
      fill_registry_->Rebuild();
    // Initialization belongs to build/DDL, so the first mutation can already
    // restrict source evaluation to its affected carrier keys.
    if (fill_registry_->HasSourceIndexes())
      fill_registry_->RefreshSourceQueries(g_, snapshot_timestamp_, allocator_);
  }
}

}  // namespace neug
