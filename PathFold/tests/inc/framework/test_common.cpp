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
#include "framework/test_common.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "framework/workloads/bi/validation.h"
#include "framework/typed_scalar_results.h"
#include "neug/compiler/common/constants.h"

#include <algorithm>
#include <array>
#include <bit>
#include <cctype>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <map>
#include <numeric>
#include <optional>
#include <stdexcept>
#include <unordered_map>
#include <unordered_set>
#if defined(NEUG_INC_WITH_MIMALLOC)
#include <mimalloc.h>
#elif defined(__GLIBC__)
#include <malloc.h>
#endif
#include <random>
#include <set>
#include <sstream>
#include <utility>

namespace inc_test {
namespace {

std::vector<std::string> splitStatements(const std::string& text) {
  std::vector<std::string> statements;
  std::string current;
  char quote = 0;
  bool line_comment = false, block_comment = false, has_code = false;
  for (size_t i = 0; i < text.size(); ++i) {
    const char c = text[i];
    const char next = i + 1 < text.size() ? text[i + 1] : '\0';
    if (line_comment) {
      current.push_back(c);
      if (c == '\n')
        line_comment = false;
      continue;
    }
    if (block_comment) {
      current.push_back(c);
      if (c == '*' && next == '/') {
        current.push_back(text[++i]);
        block_comment = false;
      }
      continue;
    }
    if (quote != 0) {
      current.push_back(c);
      if (c == '\\' && next != '\0') {
        current.push_back(text[++i]);
      } else if (c == quote) {
        if (next == quote)
          current.push_back(text[++i]);
        else
          quote = 0;
      }
      continue;
    }
    if (c == '/' && (next == '/' || next == '*')) {
      line_comment = next == '/';
      block_comment = next == '*';
      current.push_back(c);
      current.push_back(text[++i]);
    } else if (c == ';') {
      if (has_code) {
        statements.push_back(current);
      }
      current.clear();
      has_code = false;
    } else {
      current.push_back(c);
      if (c == '\'' || c == '"' || c == '`')
        quote = c;
      has_code |= !std::isspace(static_cast<unsigned char>(c));
    }
  }
  if (has_code) {
    statements.push_back(current);
  }
  return statements;
}

std::string canonicalFillTarget(std::string target) {
  target.erase(std::remove_if(target.begin(), target.end(),
                              [](unsigned char c) { return std::isspace(c); }),
               target.end());
  std::transform(target.begin(), target.end(), target.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  return target;
}

std::string fillTarget(const std::string& statement) {
  std::string body;
  std::istringstream lines(statement);
  std::string line;
  bool seen_non_comment = false;
  while (std::getline(lines, line)) {
    auto first = line.find_first_not_of(" \t\r\n");
    if (first == std::string::npos)
      continue;
    if (!seen_non_comment && line.compare(first, 2, "//") == 0)
      continue;
    seen_non_comment = true;
    body += line;
    body.push_back(' ');
  }
  std::istringstream input(body);
  std::string keyword, target;
  input >> keyword >> target;
  int paren_depth = 0;
  for (char c : target) {
    if (c == '(')
      ++paren_depth;
    else if (c == ')')
      --paren_depth;
  }
  std::string token;
  while (paren_depth > 0 && input >> token) {
    target += token;
    for (char c : token) {
      if (c == '(')
        ++paren_depth;
      else if (c == ')')
        --paren_depth;
    }
  }
  std::transform(keyword.begin(), keyword.end(), keyword.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  return keyword == "FILL" ? canonicalFillTarget(std::move(target)) : "";
}

bool readIndexStatements(const IndexSpec& spec,
                         std::vector<std::string>& statements) {
  const auto path = indexDefinitionPath(spec);
  std::ifstream input(path);
  if (!input) {
    std::cerr << "Cannot open index definition: " << path << std::endl;
    return false;
  }
  std::ostringstream contents;
  contents << input.rdbuf();
  if (spec.name == "bi13") {
    const auto parameterPath = path.parent_path() / "parameter.cypher";
    std::ifstream parameterInput(parameterPath);
    if (!parameterInput) {
      std::cerr << "Cannot open BI13 parameter definition: " << parameterPath
                << std::endl;
      return false;
    }
    std::ostringstream parameterContents;
    parameterContents << parameterInput.rdbuf();
    auto parameterQuery = parameterContents.str();
    const auto placeholder = parameterQuery.find("{}");
    if (placeholder == std::string::npos ||
        parameterQuery.find("{}", placeholder + 2) != std::string::npos)
      throw std::runtime_error(
          "Expected exactly one endDate placeholder in BI13 FILL");
    parameterQuery.replace(placeholder, 2, bi::bi13EndDate());
    contents << '\n' << parameterQuery;
    std::cout << "Definition parameter: endDate=" << bi::bi13EndDate()
              << std::endl;
  }
  std::cout << "Index definition: " << path << std::endl;
  statements = splitStatements(contents.str());
  return true;
}

[[maybe_unused]] std::vector<std::string> parseRow(const std::string& row) {
  std::vector<std::string> values;
  size_t start = 0;
  while (true) {
    const auto comma = row.find(',', start);
    auto value =
        row.substr(start, comma == std::string::npos ? comma : comma - start);
    const auto first = value.find_first_not_of(" \t");
    const auto last = value.find_last_not_of(" \t");
    value =
        first == std::string::npos ? "" : value.substr(first, last - first + 1);
    values.push_back(value);
    if (comma == std::string::npos)
      break;
    start = comma + 1;
  }
  return values;
}

neug::Property parseVertexId(const neug::Schema& schema, neug::label_t label,
                             const std::string& value) {
  const auto primary_keys = schema.get_vertex_primary_key(label);
  if (primary_keys.size() != 1) {
    throw std::runtime_error("Expected exactly one vertex primary key");
  }
  return neug::parse_property_from_string(std::get<0>(primary_keys[0]).id(),
                                          value);
}

[[maybe_unused]] auto advance(neug::QueryResult& result, size_t count) {
  auto it = result.begin();
  while (count-- > 0)
    ++it;
  return it;
}

bool mutate(DirectMutator& mutator, const EdgeGroup& edge_group,
            const EdgeSample& sample, bool insert,
            const std::vector<size_t>* prefix_counts) {
  if (sample.size() != edge_group.variants.size() ||
      (prefix_counts && prefix_counts->size() != sample.size())) return false;
  if (prefix_counts)
    for (size_t i = 0; i < sample.size(); ++i)
      if ((*prefix_counts)[i] > sample[i].size()) return false;
  bool ok = true;
  auto& graph = mutator.interface();
  for (size_t variant_index = 0; variant_index < edge_group.variants.size();
       ++variant_index) {
    const auto& variant = edge_group.variants[variant_index];
    const auto& rows = sample[variant_index];
    const auto source_label =
        graph.schema().get_vertex_label_id(variant.source_label);
    const auto destination_label =
        graph.schema().get_vertex_label_id(variant.destination_label);
    const auto edge_label =
        graph.schema().get_edge_label_id(variant.edge_label);
    const auto property_names = graph.schema().get_edge_property_names(
        variant.source_label, variant.destination_label, variant.edge_label);
    const auto property_types = graph.schema().get_edge_properties_id(
        source_label, destination_label, edge_label);
    if (rows.empty())
      continue;
    const size_t begin = 0;
    const size_t end = prefix_counts ? (*prefix_counts)[variant_index] : rows.size();
    if (insert) {
      std::vector<
          std::tuple<neug::vid_t, neug::vid_t, std::vector<neug::Property>>>
          edges;
      edges.reserve(end - begin);
      for (size_t row_index = begin; row_index < end; ++row_index) {
        const auto& row = rows[row_index].values;
        neug::vid_t source_vid = 0, destination_vid = 0;
        const auto source_id =
            parseVertexId(graph.schema(), source_label, row[0]);
        const auto destination_id =
            parseVertexId(graph.schema(), destination_label, row[1]);
        if (!graph.GetVertexIndex(source_label, source_id, source_vid) ||
            !graph.GetVertexIndex(destination_label, destination_id,
                                  destination_vid)) {
          std::cerr << "Cannot resolve sampled edge endpoints for "
                    << edge_group.name << std::endl;
          ok = false;
          continue;
        }
        std::vector<neug::Property> properties;
        properties.reserve(property_names.size());
        for (size_t property = 0; property < property_names.size();
             ++property) {
          const auto found =
              std::find(variant.properties.begin(), variant.properties.end(),
                        property_names[property]);
          if (found == variant.properties.end()) {
            if (property_names[property].starts_with(
                    neug::common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) {
              // Restored carrier edges start with empty aggregate state;
              // their insertion event rebuilds the materialized values.
              properties.push_back(neug::get_default_value(property_types[property]));
              continue;
            }
            const auto default_value =
                variant.property_defaults.find(property_names[property]);
            if (default_value == variant.property_defaults.end()) {
              if (property_names[property] == "metaedge") {
                properties.push_back(neug::parse_property_from_string(
                    property_types[property], variant.edge_label));
                continue;
              }
              std::cerr << "Missing preserved property "
                        << property_names[property] << " for "
                        << edge_group.name << std::endl;
              ok = false;
              properties.push_back(neug::Property::empty());
              continue;
            }
            properties.push_back(neug::parse_property_from_string(
                property_types[property], default_value->second));
            continue;
          }
          const auto input_index =
              2 + static_cast<size_t>(found - variant.properties.begin());
          properties.push_back(neug::parse_property_from_string(
              property_types[property], row[input_index]));
        }
        edges.emplace_back(source_vid, destination_vid, std::move(properties));
      }
      const auto status = graph.BatchAddEdges(source_label, destination_label,
                                              edge_label, edges);
      if (!status.ok()) {
        std::cerr << "Direct BatchAddEdges failed: " << status.ToString()
                  << std::endl;
        ok = false;
      }
    } else {
      std::vector<std::tuple<neug::vid_t, neug::vid_t>> edges;
      edges.reserve(end - begin);
      for (size_t row_index = begin; row_index < end; ++row_index) {
        const auto& row = rows[row_index].values;
        neug::vid_t source_vid = 0, destination_vid = 0;
        const auto source_id =
            parseVertexId(graph.schema(), source_label, row[0]);
        const auto destination_id =
            parseVertexId(graph.schema(), destination_label, row[1]);
        if (!graph.GetVertexIndex(source_label, source_id, source_vid) ||
            !graph.GetVertexIndex(destination_label, destination_id,
                                  destination_vid)) {
          std::cerr << "Cannot resolve sampled edge endpoints for "
                    << edge_group.name << std::endl;
          ok = false;
          continue;
        }
        edges.emplace_back(source_vid, destination_vid);
      }
      // FinBench has parallel transfers with different amounts/timestamps.
      // Endpoint-only deletion can remove a different physical edge from the
      // sampled row, making reinsertion silently change the base database.
      neug::Status status;
      if (edges.size() != end - begin) return false;
      if (variant.delete_by_properties) {
        const auto outgoing = graph.GetGenericOutgoingGraphView(
            source_label, destination_label, edge_label);
        const auto incoming = graph.GetGenericIncomingGraphView(
            destination_label, source_label, edge_label);
        std::vector<neug::EdgeDataAccessor> accessors;
        std::vector<neug::DataTypeId> types;
        for (const auto& name : variant.properties) {
          const auto position = std::find(property_names.begin(), property_names.end(), name);
          if (position == property_names.end()) throw std::runtime_error("Missing sampled property " + name);
          types.push_back(property_types[position - property_names.begin()]);
          accessors.push_back(graph.GetEdgeDataAccessor(source_label, destination_label, edge_label, name));
        }
        auto token = [](const neug::Property& value) {
          std::ostringstream out;
          if (value.type() == neug::DataTypeId::kDouble)
            out << std::setprecision(std::numeric_limits<double>::max_digits10) << value.as_double();
          else if (value.type() == neug::DataTypeId::kFloat)
            out << std::setprecision(std::numeric_limits<float>::max_digits10) << value.as_float();
          else out << value.to_string();
          const auto text = out.str();
          return std::to_string(text.size()) + ":" + text;
        };
        using Offset = std::pair<int32_t, int32_t>;
        std::map<neug::vid_t, std::map<std::string, std::vector<Offset>>> candidates;
        std::vector<std::pair<neug::vid_t, int32_t>> oe, ie;
        for (size_t i = 0; i < edges.size(); ++i) {
          const auto [src, dst] = edges[i];
          auto [source, added] = candidates.try_emplace(src);
          if (added) {
            auto adjacent = outgoing.get_edges(src);
            for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
              std::string key = std::to_string(edge.get_vertex()) + ":";
              for (const auto& accessor : accessors) key += token(accessor.get_data(edge));
              neug::execution::EdgeRecord record;
              record.src = src;
              record.dst = edge.get_vertex();
              record.dir = neug::execution::Direction::kOut;
              record.prop = edge.get_data_ptr();
              const auto offsets = neug::record_to_csr_offset_pair(outgoing, incoming, record,
                  graph.schema().get_edge_properties(source_label, destination_label, edge_label));
              source->second[key].emplace_back(edge.get_offset(), offsets.second);
            }
          }
          std::string key = std::to_string(dst) + ":";
          for (size_t p = 0; p < types.size(); ++p)
            key += token(neug::parse_property_from_string(types[p], rows[i].values[p + 2]));
          auto found = source->second.find(key);
          if (found == source->second.end() || found->second.empty())
            throw std::runtime_error("Sampled physical edge missing in " + edge_group.name);
          const auto offsets = found->second.back();
          found->second.pop_back();
          oe.emplace_back(src, offsets.first);
          ie.emplace_back(dst, offsets.second);
        }
        status = graph.BatchDeleteEdges(source_label, destination_label, edge_label, oe, ie);
      } else {
        status = graph.BatchDeleteEdges(source_label, destination_label, edge_label, edges);
      }
      if (!status.ok()) {
        std::cerr << "Direct BatchDeleteEdges failed: " << status.ToString()
                  << std::endl;
        ok = false;
      }
    }
  }
  return ok;
}

}  // namespace

DirectMutator::DirectMutator(neug::NeugDB& db)
    : db_(db), allocator_(neug::MemoryStrategy::kMemoryOnly, "") {
  refresh();
}

void DirectMutator::refresh() {
  interface_ = std::make_unique<neug::StorageAPUpdateInterface>(
      db_.graph(), 0, allocator_, &db_.getFillIndexRegistry());
}

bool execute(neug::Connection& connection, const std::string& query,
             const char* mode, double* internal_execution_seconds,
             double* internal_writeback_seconds) {
  auto result = connection.Query(query, mode);
  if (result) {
    if (internal_execution_seconds != nullptr) {
      *internal_execution_seconds = result->execution_time_ns() / 1e9;
    }
    if (internal_writeback_seconds != nullptr) {
      const auto writeback = result->fill_writeback_time_ns();
      if (!writeback || *writeback < 0 ||
          *writeback > result->execution_time_ns()) {
        std::cerr << "Missing or invalid FILL writeback timing" << std::endl;
        return false;
      }
      *internal_writeback_seconds = *writeback / 1e9;
    }
    return true;
  }
  std::cerr << "Query failed: " << result.error().ToString() << '\n'
            << query.substr(0, 1000) << std::endl;
  return false;
}

bool setupIndex(neug::Connection& connection, const IndexSpec& spec) {
  std::vector<std::string> statements;
  if (!readIndexStatements(spec, statements))
    return false;
  for (const auto& statement : statements) {
    if (!execute(connection, statement))
      return false;
  }
  return true;
}

bool setupIndexForBenchmark(
    neug::Connection& connection, const IndexSpec& spec,
    const std::vector<std::string>& fill_targets,
    std::vector<double>& fill_execution_seconds_by_target,
    std::vector<double>* fill_writeback_seconds_by_target) {
  fill_execution_seconds_by_target.assign(fill_targets.size(), 0.0);
  if (fill_writeback_seconds_by_target)
    fill_writeback_seconds_by_target->assign(fill_targets.size(), 0.0);
  std::vector<std::string> statements;
  if (!readIndexStatements(spec, statements))
    return false;

  std::map<std::string, size_t> expected;
  for (size_t i = 0; i < fill_targets.size(); ++i)
    expected.emplace(canonicalFillTarget(fill_targets[i]), i);
  std::set<std::string> measured;
  for (const auto& statement : statements) {
    const auto target = fillTarget(statement);
    const auto expected_target = expected.find(target);
    const bool measure = expected_target != expected.end();
    double internal_execution_seconds = 0.0;
    double internal_writeback_seconds = 0.0;
    if (!execute(connection, statement, "update",
                 &internal_execution_seconds,
                 measure && fill_writeback_seconds_by_target
                     ? &internal_writeback_seconds : nullptr)) {
      return false;
    }
    if (measure) {
      if (internal_execution_seconds <= 0.0) {
        std::cerr << "Missing internal execution timing for FILL target "
                  << target << std::endl;
        return false;
      }
      fill_execution_seconds_by_target[expected_target->second] +=
          internal_execution_seconds;
      if (fill_writeback_seconds_by_target)
        (*fill_writeback_seconds_by_target)[expected_target->second] +=
            internal_writeback_seconds;
      measured.insert(target);
    }
  }
  if (measured.size() != expected.size()) {
    std::cerr << "Missing benchmark FILL target(s) for " << spec.name << ':';
    for (const auto& [target, _] : expected) {
      if (measured.count(target) == 0) {
        std::cerr << ' ' << target;
      }
    }
    std::cerr << std::endl;
    return false;
  }
  return true;
}

bool cleanupIndex(neug::NeugDB& db, neug::Connection& connection,
                  const IndexSpec* spec) {
  // Indexes must be removed before their materialized columns/tables.
  auto indexes = connection.Query("CALL show_indexes() RETURN *;", "read");
  if (indexes) {
    std::vector<std::pair<std::string, std::string>> names;
    for (size_t i = 0; i < indexes->length(); ++i) {
      const auto fields = neug::test::exact_row_values(*indexes, i);
      if (fields.size() >= 2 && fields[1].find("fill_") != std::string::npos) {
        names.emplace_back(fields[0], fields[1]);
      }
    }
    for (const auto& [table, name] : names) {
      if (!execute(connection, "CALL drop_index('" + table + "', '" + name +
                                   "') RETURN *;")) {
        return false;
      }
    }
  }
  db.getFillIndexRegistry().Clear();

  std::vector<std::string> cleanup;
  if (spec != nullptr && !spec->cleanup_queries.empty()) {
    cleanup = spec->cleanup_queries;
  }
  for (const auto& statement : cleanup) {
    if (!execute(connection, statement))
      return false;
  }
  return true;
}

std::vector<std::string> snapshot(neug::Connection& connection,
                                  const IndexSpec& spec, bool& ok) {
  std::vector<std::string> rows;
  ok = true;
  for (size_t query_index = 0; query_index < spec.snapshot_queries.size();
       ++query_index) {
    auto result = connection.Query(spec.snapshot_queries[query_index], "read");
    if (!result) {
      std::cerr << "Snapshot failed: " << result.error().ToString() << '\n'
                << spec.snapshot_queries[query_index] << std::endl;
      ok = false;
      continue;
    }
    for (size_t row = 0; row < result->length(); ++row) {
      rows.push_back(std::to_string(query_index) + ":" +
                     neug::test::canonical_row(*result, row));
    }
  }
  std::sort(rows.begin(), rows.end());
  return rows;
}

bool compareSnapshots(const std::vector<std::string>& incremental,
                      const std::vector<std::string>& rebuilt,
                      const std::string& label) {
  if (incremental == rebuilt) {
    std::cout << "  " << label << ": OK (" << incremental.size() << " rows)"
              << std::endl;
    return true;
  }
  size_t only_incremental = 0, only_rebuilt = 0, shown = 0;
  size_t i = 0, j = 0;
  while (i < incremental.size() || j < rebuilt.size()) {
    if (j == rebuilt.size() ||
        (i < incremental.size() && incremental[i] < rebuilt[j])) {
      ++only_incremental;
      if (shown++ < 10)
        std::cout << "    incremental only: " << incremental[i] << '\n';
      ++i;
    } else if (i == incremental.size() || rebuilt[j] < incremental[i]) {
      ++only_rebuilt;
      if (shown++ < 10)
        std::cout << "    rebuilt only:     " << rebuilt[j] << '\n';
      ++j;
    } else {
      ++i;
      ++j;
    }
  }
  std::cout << "  " << label << ": FAIL (incremental-only=" << only_incremental
            << ", rebuilt-only=" << only_rebuilt << ')' << std::endl;
  return false;
}

EdgeSample sampleEdges(neug::NeugDB& db, neug::Connection& connection,
                       const EdgeGroup& group, double percentage, uint32_t seed,
                       bool& ok, std::vector<size_t>* populations) {
  EdgeSample sample(group.variants.size());
  if (populations) populations->assign(group.variants.size(), 0);
  ok = true;
  for (size_t variant_index = 0; variant_index < group.variants.size();
       ++variant_index) {
    const auto& variant = group.variants[variant_index];
#if defined(NEUG_INC_WITH_MIMALLOC) || defined(__GLIBC__)
    // Graph loading and the preceding mutation group may leave large free
    // arenas resident. Release them before materializing another full edge
    // result. This is outside both FILL and maintenance timing.
    auto residentKiB = []() -> uint64_t {
      std::ifstream status("/proc/self/status");
      std::string line;
      while (std::getline(status, line)) {
        if (line.compare(0, 6, "VmRSS:") == 0) {
          std::istringstream value(line.substr(6));
          uint64_t kib = 0;
          value >> kib;
          return kib;
        }
      }
      return 0;
    };
    const auto rssBefore = residentKiB();
#if defined(NEUG_INC_WITH_MIMALLOC)
    mi_collect(true);
    const char* collector = "mimalloc";
#else
    malloc_trim(0);
    const char* collector = "glibc";
#endif
    std::cout << "SAMPLE_MEMORY before_rss_kib=" << rssBefore
              << " after_rss_kib=" << residentKiB()
              << " collector=" << collector << std::endl;
#endif
    // Sample endpoints by each label's primary key (LDBC and FinBench use
    // `id`; the LSQB definitions key on ForumId, PostId, ...).
    const auto& schema = db.schema();
    const auto& sourceKey = schema.get_vertex_primary_key_name(
        schema.get_vertex_label_id(variant.source_label));
    const auto& destinationKey = schema.get_vertex_primary_key_name(
        schema.get_vertex_label_id(variant.destination_label));
    std::ostringstream query;
    query << "MATCH (a:" << variant.source_label
          << ")-[e:" << variant.edge_label
          << "]->(b:" << variant.destination_label << ") RETURN a." << sourceKey
          << ", b." << destinationKey;
    for (const auto& property : variant.properties)
      query << ", e." << property;
    const bool compactGroup =
        group.name == "HASCREATOR_POST" || group.name == "HASCREATOR_COMMENT" ||
        group.name == "CONTAINEROF" || group.name == "REPLYOF_COMMENT" ||
        group.name == "REPLYOF_POST" || group.name == "HASMEMBER" ||
        group.name == "ISLOCATEDIN" || group.name == "ISPARTOF" ||
        group.name == "KNOWS" || group.name == "HASCREATOR" || group.name == "REPLYOF";
    if (compactGroup &&
        (variant.properties.empty() ||
         variant.properties == std::vector<std::string>{"creationDate"} ||
         variant.properties == std::vector<std::string>{"joinDate"})) {
      struct CompactEdge {
        neug::vid_t source, destination;
        int64_t creationDate;
      };
      const auto src = db.schema().get_vertex_label_id(variant.source_label);
      const auto dst =
          db.schema().get_vertex_label_id(variant.destination_label);
      const auto rel = db.schema().get_edge_label_id(variant.edge_label);
      const auto view =
          db.graph().GetGenericOutgoingGraphView(src, dst, rel, 0);
      using Accessor = decltype(db.graph().GetEdgeDataAccessor(src, dst, rel,
                                                               "creationDate"));
      std::optional<Accessor> dates;
      bool integerDate = false;
      if (!variant.properties.empty())
        dates.emplace(
            db.graph().GetEdgeDataAccessor(src, dst, rel, variant.properties.front()));
      if (dates) {
        const auto table = db.schema().get_edge_schema(src, dst, rel);
        const auto type = table->properties[table->get_property_index(variant.properties.front())].id();
        integerDate = type == neug::DataTypeId::kInt64;
        if (!integerDate && type != neug::DataTypeId::kTimestampMs)
          throw std::runtime_error("Compact edge sampling requires INT64 or TIMESTAMP dates");
      }
      std::vector<CompactEdge> edges;
      edges.reserve(db.graph().EdgeNum(src, rel, dst));
      db.graph().GetVertexSet(src, 0).foreach_vertex([&](neug::vid_t vertex) {
        auto adjacent = view.get_edges(vertex);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
          edges.push_back(
              {vertex, it.get_vertex(),
               dates ? (integerDate ? dates->get_data(it).as_int64()
                                    : dates->get_data(it).as_datetime().milli_second) : 0});
      });
      std::vector<size_t> positions(edges.size());
      if (populations) (*populations)[variant_index] = edges.size();
      std::iota(positions.begin(), positions.end(), 0);
      std::mt19937 rng(seed + static_cast<uint32_t>(variant_index * 7919));
      std::shuffle(positions.begin(), positions.end(), rng);
      size_t count = static_cast<size_t>(edges.size() * percentage / 100.0);
      if (!edges.empty() && percentage > 0.0)
        count = std::max<size_t>(1, count);
      count = std::min(count, edges.size());
      sample[variant_index].reserve(count);
      uint64_t positionFingerprint = 1469598103934665603ULL;
      for (size_t i = 0; i < count; ++i) {
        const auto& edge = edges[positions[i]];
        EdgeRow row{{db.graph().GetOid(src, edge.source, 0).to_string(),
                     db.graph().GetOid(dst, edge.destination, 0).to_string()}};
        if (dates)
          row.values.push_back(integerDate ? std::to_string(edge.creationDate)
                                          : neug::DateTime(edge.creationDate).to_string());
        sample[variant_index].push_back(std::move(row));
        positionFingerprint ^= positions[i];
        positionFingerprint *= 1099511628211ULL;
      }
      if (std::getenv("NEUG_VALIDATE_CSR_EDGE_SAMPLE")) {
        auto reference = connection.Query(query.str(), "read");
        size_t mismatches = 0;
        if (!reference || reference->length() != edges.size()) {
          ok = false;
          std::cerr << "SAMPLE_EQUIVALENCE population mismatch" << std::endl;
        } else {
          for (size_t i = 0; i < count; ++i) {
            const auto expected =
                neug::test::exact_row_values(*reference, positions[i]);
            if (expected != sample[variant_index][i].values) {
              if (++mismatches <= 3) {
                std::cerr << "SAMPLE_EQUIVALENCE row=" << positions[i]
                          << " expected=";
                for (auto& value : expected)
                  std::cerr << value << ',';
                std::cerr << " actual=";
                for (auto& value : sample[variant_index][i].values)
                  std::cerr << value << ',';
                std::cerr << std::endl;
              }
            }
          }
          ok = (mismatches == 0) && ok;
        }
        std::cout << "SAMPLE_EQUIVALENCE " << group.name << " checked=" << count
                  << " mismatches=" << mismatches << " ok=" << ok << std::endl;
        if (!ok)
          return sample;
      }
      std::cout << "SAMPLE method=compact-csr seed="
                << seed + static_cast<uint32_t>(variant_index * 7919)
                << " positions_hash=" << positionFingerprint << std::endl;
      std::cout << "    " << variant.source_label << "-[:" << variant.edge_label
                << "]->" << variant.destination_label << ": " << edges.size()
                << " total, " << count << " sampled" << std::endl;
      continue;
    }
    auto result = connection.Query(query.str(), "read");
    if (!result) {
      std::cerr << "Edge fetch failed: " << result.error().ToString() << '\n'
                << query.str() << std::endl;
      ok = false;
      continue;
    }
    // Shuffle row positions with the same RNG and population size as before.
    // This preserves the selected rows/order while avoiding strings for every
    // unselected edge (especially expensive for SF10 timestamp columns).
    const size_t total = result->length();
    if (populations) (*populations)[variant_index] = total;
    std::vector<size_t> positions(total);
    std::iota(positions.begin(), positions.end(), 0);
    std::mt19937 rng(seed + static_cast<uint32_t>(variant_index * 7919));
    std::shuffle(positions.begin(), positions.end(), rng);
    size_t count = static_cast<size_t>(total * percentage / 100.0);
    if (total != 0 && percentage > 0.0)
      count = std::max<size_t>(1, count);
    count = std::min(count, total);
    sample[variant_index].reserve(count);
    uint64_t positionFingerprint = 1469598103934665603ULL;
    for (size_t i = 0; i < count; ++i) {
      const auto row = positions[i];
      auto values = neug::test::exact_row_values(*result, row);
      if (values.size() != variant.properties.size() + 2) {
        std::cerr << "Unexpected sampled edge row: " << row << std::endl;
        ok = false;
        continue;
      }
      sample[variant_index].push_back({std::move(values)});
      positionFingerprint ^= row;
      positionFingerprint *= 1099511628211ULL;
    }
    std::cout << "SAMPLE seed="
              << seed + static_cast<uint32_t>(variant_index * 7919)
              << " positions_hash=" << positionFingerprint << std::endl;
    std::cout << "    " << variant.source_label << "-[:" << variant.edge_label
              << "]->" << variant.destination_label << ": " << total
              << " total, " << count << " sampled" << std::endl;
  }
  return sample;
}

int64_t sampleSize(const EdgeSample& sample) {
  int64_t size = 0;
  for (const auto& rows : sample)
    size += static_cast<int64_t>(rows.size());
  return size;
}

bool deleteEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample, const std::vector<size_t>* prefix_counts) {
  return mutate(mutator, group, sample, false, prefix_counts);
}

bool insertEdges(DirectMutator& mutator, const EdgeGroup& group,
                 const EdgeSample& sample, const std::vector<size_t>* prefix_counts) {
  return mutate(mutator, group, sample, true, prefix_counts);
}

bool validateMaintenanceSubscriptions(neug::NeugDB& db,
                                      const EdgeGroup& group, bool every_variant) {
  bool ok = true;
  std::set<std::string> found_targets;
  for (const auto& variant : group.variants) {
    const auto& schema = db.schema();
    const auto subscribers = db.getFillIndexRegistry().GetMaintainers(
        schema.get_edge_label_id(variant.edge_label),
        schema.get_vertex_label_id(variant.source_label),
        schema.get_vertex_label_id(variant.destination_label));
    for (const auto& target : group.fill_targets) {
      const auto wanted = canonicalFillTarget(target);
      const bool direct = std::any_of(
          subscribers.begin(), subscribers.end(), [&](const auto& index) {
            return canonicalFillTarget(index->target_name()) == wanted;
          });
      // BI4_MESSAGE_COUNT is maintained when the shared ROOT_POST updater
      // changes derived ROOT_POST edges after a physical REPLYOF mutation.
      const bool via_root_post = !direct &&
          group.name.starts_with("REPLYOF_COMMENT_") &&
          wanted == "BI4_MESSAGE_COUNT()" &&
          std::any_of(subscribers.begin(), subscribers.end(),
                      [&](const auto& index) {
                        return canonicalFillTarget(index->target_name()) ==
                               "ROOT_POST()";
                      });
      const bool found = direct || via_root_post;
      if (found) found_targets.insert(wanted);
      if (every_variant || found) {
        std::cout << "SUBSCRIPTION target=" << target
                  << " edge=" << variant.source_label << '-' << variant.edge_label
                  << '-' << variant.destination_label << " registered=" << found
                  << " via_root_post=" << via_root_post
                  << std::endl;
      }
      if (every_variant) ok = found && ok;
    }
  }
  for (const auto& target : group.fill_targets) {
    if (!found_targets.count(canonicalFillTarget(target))) {
      std::cerr << "SUBSCRIPTION target=" << target << " group=" << group.name
                << " registered=0" << std::endl;
      ok = false;
    }
  }
  return ok;
}

std::string baseEdgeFingerprint(neug::NeugDB& db, const EdgeGroup& group) {
  uint64_t count = 0, sum = 0, xors = 0;
  for (const auto& variant : group.variants) {
    const auto src = db.schema().get_vertex_label_id(variant.source_label);
    const auto dst = db.schema().get_vertex_label_id(variant.destination_label);
    const auto rel = db.schema().get_edge_label_id(variant.edge_label);
    const auto view = db.graph().GetGenericOutgoingGraphView(src, dst, rel, 0);
    using Accessor =
        decltype(db.graph().GetEdgeDataAccessor(src, dst, rel, "creationDate"));
    std::vector<Accessor> properties;
    for (const auto& name : variant.properties)
      properties.push_back(db.graph().GetEdgeDataAccessor(src, dst, rel, name));
    db.graph().GetVertexSet(src, 0).foreach_vertex([&](neug::vid_t vertex) {
      auto edges = view.get_edges(vertex);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        uint64_t hash = 1469598103934665603ULL;
        auto mix = [&](uint64_t v) {
          for (unsigned i = 0; i != 8; ++i) {
            hash ^= (v >> (i * 8)) & 255;
            hash *= 1099511628211ULL;
          }
        };
        mix(src);
        mix(dst);
        mix(rel);
        mix(vertex);
        mix(it.get_vertex());
        for (const auto& property : properties) {
          const auto value = property.get_data(it);
          mix(static_cast<uint64_t>(value.type()));
          if (value.type() == neug::DataTypeId::kTimestampMs) mix(value.as_datetime().milli_second);
          else if (value.type() == neug::DataTypeId::kInt64) mix(value.as_int64());
          else if (value.type() == neug::DataTypeId::kDouble) mix(std::bit_cast<uint64_t>(value.as_double()));
          else if (value.type() == neug::DataTypeId::kFloat) mix(std::bit_cast<uint32_t>(value.as_float()));
          else {
            const auto text = value.to_string();
            mix(text.size());
            for (unsigned char c : text) mix(c);
          }
        }
        ++count;
        sum += hash;
        xors ^= hash;
      }
    });
  }
  return std::to_string(count) + ":" + std::to_string(sum) + ":" +
         std::to_string(xors);
}

}  // namespace inc_test
