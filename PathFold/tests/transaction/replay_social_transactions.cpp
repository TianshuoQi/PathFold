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
// Replay real LDBC update events through NeuG's explicit TP transactions.
#include <glog/logging.h>
#include <rapidjson/document.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>

#include <algorithm>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/execution/execute/query_cache.h"
#include "neug/main/neug_db.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/storages/loader/loading_config.h"
#include "neug/transaction/read_transaction.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/local_wal_parser.h"
#include "neug/transaction/wal/local_wal_writer.h"

namespace fs = std::filesystem;
namespace social {
using Clock = std::chrono::steady_clock;
using Vertex = std::pair<std::string, int64_t>;
using Edge = std::tuple<Vertex, std::string, Vertex>;
using Properties = std::vector<std::string>;

void require(bool value, const std::string& message) {
  if (!value)
    throw std::runtime_error(message);
}

rapidjson::Document parse(const std::string& text) {
  rapidjson::Document document;
  document.Parse(text.c_str());
  require(!document.HasParseError() && document.IsObject(),
          "Invalid JSON object");
  return document;
}

std::string string(const rapidjson::Value& object, const char* key) {
  require(object.HasMember(key) && object[key].IsString(),
          std::string("Missing string field: ") + key);
  return {object[key].GetString(), object[key].GetStringLength()};
}

int64_t integer(const rapidjson::Value& object, const char* key) {
  require(object.HasMember(key) && object[key].IsInt64(),
          std::string("Missing integer field: ") + key);
  return object[key].GetInt64();
}

struct Operation {
  std::string action;
  Vertex vertex, src, dst;
  std::string relation;
  std::map<std::string, std::string> properties;
  std::string source;

  explicit Operation(const rapidjson::Value& value) {
    action = string(value, "op");
    require(action == "insert_vertex" || action == "delete_vertex" ||
                action == "insert_edge" || action == "delete_edge",
            "Unknown operation: " + action);
    if (is_vertex()) {
      vertex = {string(value, "label"), integer(value, "id")};
    } else {
      src = {string(value, "src_label"), integer(value, "src")};
      dst = {string(value, "dst_label"), integer(value, "dst")};
      relation = string(value, "label");
    }
    if (value.HasMember("properties")) {
      require(value["properties"].IsObject(), "Properties must be an object");
      for (const auto& member : value["properties"].GetObject()) {
        require(member.value.IsString(), "Raw CSV properties must be strings");
        properties.emplace(member.name.GetString(), member.value.GetString());
      }
    }
    if (value.HasMember("source")) {
      source = string(value["source"], "file") + ":" +
               std::to_string(integer(value["source"], "line"));
    }
  }
  bool is_vertex() const { return action.ends_with("_vertex"); }
  Edge edge() const { return {src, relation, dst}; }
};

std::string name(const Vertex& vertex) {
  return vertex.first + ":" + std::to_string(vertex.second);
}

std::string name(const Edge& edge) {
  return name(std::get<0>(edge)) + "-" + std::get<1>(edge) + "->" +
         name(std::get<2>(edge));
}

neug::label_t label(const neug::Schema& schema, const Vertex& vertex) {
  require(schema.contains_vertex_label(vertex.first),
          "Unknown label " + vertex.first);
  return schema.get_vertex_label_id(vertex.first);
}

std::vector<neug::Property> properties(const neug::Schema& schema,
                                       const Operation& op) {
  std::vector<std::string> names;
  std::vector<neug::DataType> types;
  if (op.is_vertex()) {
    auto v = label(schema, op.vertex);
    names = schema.get_vertex_property_names(v);
    types = schema.get_vertex_properties(v);
  } else {
    auto s = label(schema, op.src), d = label(schema, op.dst);
    auto e = schema.get_edge_label_id(op.relation);
    require(schema.exist(s, d, e), "Unknown edge triplet " + name(op.edge()));
    names = schema.get_edge_property_names(s, d, e);
    types = schema.get_edge_properties(s, d, e);
  }
  std::vector<neug::Property> result;
  for (size_t i = 0; i < names.size(); ++i) {
    auto it = op.properties.find(names[i]);
    require(it != op.properties.end(),
            "Missing property " + names[i] + " at " + op.source);
    result.push_back(
        neug::parse_property_from_string(types[i].id(), it->second));
  }
  require(names.size() == op.properties.size(),
          "Unexpected CSV property at " + op.source);
  return result;
}

std::string canonical(const neug::Property& property) {
  return std::to_string(static_cast<int>(property.type())) + ":" +
         property.to_string();
}

Properties canonical(const std::vector<neug::Property>& values) {
  Properties result;
  for (const auto& value : values)
    result.push_back(canonical(value));
  return result;
}

struct Triplet {
  neug::label_t src, dst, edge;
  std::string source_name, destination_name, edge_name;
};

std::vector<Triplet> triplets(const neug::Schema& schema) {
  std::vector<Triplet> result;
  for (size_t s = 0; s < schema.vertex_label_frontier(); ++s) {
    if (!schema.vertex_label_valid(s))
      continue;
    for (size_t d = 0; d < schema.vertex_label_frontier(); ++d) {
      if (!schema.vertex_label_valid(d))
        continue;
      for (size_t e = 0; e < schema.edge_label_frontier(); ++e) {
        if (!schema.edge_label_valid(e) || !schema.exist(s, d, e))
          continue;
        result.push_back(
            {static_cast<neug::label_t>(s), static_cast<neug::label_t>(d),
             static_cast<neug::label_t>(e), schema.get_vertex_label_name(s),
             schema.get_vertex_label_name(d), schema.get_edge_label_name(e)});
      }
    }
  }
  return result;
}

struct State {
  std::map<Vertex, Properties> vertices;
  std::map<Edge, std::multiset<Properties>> edges;
  bool operator==(const State&) const = default;
};

State capture(const neug::StorageReadInterface& graph,
              const std::vector<Triplet>& tables,
              const std::set<Vertex>& touched) {
  State result;
  std::map<Edge, std::multiset<Properties>> incoming;
  for (const auto& vertex : touched) {
    auto v = label(graph.schema(), vertex);
    neug::vid_t lid;
    if (!graph.GetVertexIndex(v, neug::Property::from_int64(vertex.second),
                              lid))
      continue;
    Properties props;
    auto types = graph.schema().get_vertex_properties(v);
    for (size_t i = 0; i < types.size(); ++i) {
      props.push_back(canonical(graph.GetVertexProperty(v, lid, i)));
    }
    result.vertices.emplace(vertex, std::move(props));
    for (const auto& table : tables) {
      auto collect = [&](bool outgoing) {
        auto view = outgoing ? graph.GetGenericOutgoingGraphView(
                                   table.src, table.dst, table.edge)
                             : graph.GetGenericIncomingGraphView(
                                   table.dst, table.src, table.edge);
        auto neighbors = view.get_edges(lid);
        auto types = graph.schema().get_edge_properties(table.src, table.dst,
                                                        table.edge);
        for (auto it = neighbors.begin(); it != neighbors.end(); ++it) {
          Vertex other{outgoing ? table.destination_name : table.source_name,
                       graph
                           .GetVertexId(outgoing ? table.dst : table.src,
                                        it.get_vertex())
                           .as_int64()};
          Edge key{outgoing ? vertex : other, table.edge_name,
                   outgoing ? other : vertex};
          Properties values;
          for (size_t i = 0; i < types.size(); ++i) {
            values.push_back(canonical(
                graph.GetEdgeDataAccessor(table.src, table.dst, table.edge, i)
                    .get_data(it)));
          }
          (outgoing ? result.edges : incoming)[key].insert(std::move(values));
        }
      };
      if (table.src == v)
        collect(true);
      if (table.dst == v)
        collect(false);
    }
  }
  for (const auto& [edge, values] : result.edges) {
    if (touched.contains(std::get<2>(edge))) {
      require(incoming.contains(edge) && incoming.at(edge) == values,
              "Incoming/outgoing adjacency mismatch: " + name(edge));
    }
  }
  for (const auto& [edge, values] : incoming) {
    if (touched.contains(std::get<0>(edge))) {
      require(result.edges.contains(edge) && result.edges.at(edge) == values,
              "Outgoing/incoming adjacency mismatch: " + name(edge));
    } else {
      result.edges.emplace(edge, values);
    }
  }
  return result;
}

void expect_equal(const State& expected, const State& actual,
                  const std::string& context) {
  if (expected == actual)
    return;
  std::string detail;
  for (const auto& [v, properties] : expected.vertices) {
    if (!actual.vertices.contains(v) || actual.vertices.at(v) != properties) {
      detail = " vertex " + name(v);
      break;
    }
  }
  for (const auto& [edge, properties] : expected.edges) {
    if (!actual.edges.contains(edge) || actual.edges.at(edge) != properties) {
      detail += " edge " + name(edge);
      break;
    }
  }
  throw std::runtime_error(
      context + " state mismatch:" + detail +
      " vertices expected/actual=" + std::to_string(expected.vertices.size()) +
      "/" + std::to_string(actual.vertices.size()) +
      " edges=" + std::to_string(expected.edges.size()) + "/" +
      std::to_string(actual.edges.size()));
}

State expected_after(State state, const neug::Schema& schema,
                     const std::vector<Operation>& operations) {
  for (const auto& op : operations) {
    if (op.action == "insert_vertex") {
      require(!state.vertices.contains(op.vertex),
              "Duplicate vertex " + name(op.vertex));
      state.vertices.emplace(op.vertex, canonical(properties(schema, op)));
    } else if (op.action == "insert_edge") {
      require(
          state.vertices.contains(op.src) && state.vertices.contains(op.dst),
          "Missing insert endpoint " + name(op.edge()) + " at " + op.source);
      require(!state.edges.contains(op.edge()),
              "Duplicate relationship " + name(op.edge()));
      state.edges[op.edge()].insert(canonical(properties(schema, op)));
    } else if (op.action == "delete_edge") {
      require(state.edges.contains(op.edge()) &&
                  state.edges.at(op.edge()).size() == 1,
              "Missing/nonunique delete relationship " + name(op.edge()) +
                  " at " + op.source);
      state.edges.erase(op.edge());
    } else {
      require(state.vertices.erase(op.vertex) == 1,
              "Missing delete vertex " + name(op.vertex) + " at " + op.source);
      std::erase_if(state.edges, [&](const auto& item) {
        return std::get<0>(item.first) == op.vertex ||
               std::get<2>(item.first) == op.vertex;
      });
    }
  }
  return state;
}

template <class Storage>
neug::vid_t resolve(Storage& graph, const Vertex& vertex) {
  neug::vid_t lid;
  require(graph.GetVertexIndex(label(graph.schema(), vertex),
                               neug::Property::from_int64(vertex.second), lid),
          "Missing vertex " + name(vertex));
  return lid;
}

template <class Storage>
void insert(Storage& graph, const Operation& op) {
  auto values = properties(graph.schema(), op);
  if (op.is_vertex()) {
    neug::vid_t lid;
    require(graph.AddVertex(label(graph.schema(), op.vertex),
                            neug::Property::from_int64(op.vertex.second),
                            values, lid),
            "AddVertex failed: " + op.source);
  } else {
    auto s = resolve(graph, op.src), d = resolve(graph, op.dst);
    require(graph.AddEdge(
                label(graph.schema(), op.src), s, label(graph.schema(), op.dst),
                d, graph.schema().get_edge_label_id(op.relation), values),
            "AddEdge failed: " + op.source);
  }
}

void remove_edge(neug::UpdateTransaction& txn, const Edge& edge) {
  const auto& [source, relation, destination] = edge;
  auto s = resolve(txn, source), d = resolve(txn, destination);
  require(txn.DeleteEdges(label(txn.schema(), source), s,
                          label(txn.schema(), destination), d,
                          txn.schema().get_edge_label_id(relation)),
          "DeleteEdges failed: " + name(edge));
}

void apply(neug::UpdateTransaction& txn, const std::vector<Triplet>& tables,
           const Operation& op) {
  if (op.action.starts_with("insert")) {
    insert(txn, op);
  } else if (op.action == "delete_edge") {
    remove_edge(txn, op.edge());
  } else {
    // Some relations (HASTAG, HASINTEREST, STUDYAT, WORKAT) have no delete
    // files. Remove remaining incident edges through the transaction API too,
    // so their undo/WAL/maintenance hooks participate in this same transaction.
    neug::StorageReadInterface read(txn.graph(), txn.timestamp());
    auto state = capture(read, tables, {op.vertex});
    for (const auto& [edge, ignored] : state.edges)
      remove_edge(txn, edge);
    auto lid = resolve(txn, op.vertex);
    require(txn.DeleteVertex(label(txn.schema(), op.vertex), lid),
            "DeleteVertex failed: " + op.source);
  }
}

void initialize_fixture(const fs::path& workload, const fs::path& database) {
  auto schema = neug::Schema::LoadFromYaml((workload / "schema.yaml").string());
  require(schema.has_value(), "Cannot load workload schema");
  auto loading = neug::LoadingConfig::ParseFromYamlFile(
      schema.value(), (workload / "import-full.yaml").string());
  require(loading.has_value(), "Invalid full-snapshot import configuration");
  neug::PropertyGraph graph;
  graph.Open(schema.value(), database.string(), 1);
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::StorageAPUpdateInterface storage(graph, 0, allocator);
  for (const auto& file : {"fixture-vertices.jsonl", "fixture-edges.jsonl"}) {
    std::ifstream stream(workload / file);
    require(stream.good(),
            std::string("Missing ") + file + "; generate with --fixture");
    std::string line;
    while (std::getline(stream, line))
      insert(storage, Operation(parse(line)));
    require(stream.eof(), "Failed to read fixture");
  }
  graph.Compact(true, 1.2, neug::MAX_TIMESTAMP);
  graph.Dump(false);
  graph.Clear();
}

class Engine {
 public:
  explicit Engine(const fs::path& path)
      : allocator_(neug::MemoryStrategy::kMemoryOnly, ""),
        logger_((path / "wal").string(), 0) {
    neug::NeugDBConfig config(path.string(), 1);
    config.compact_on_close = false;
    config.checkpoint_on_close = false;
    config.checkpoint_after_recovery = false;
    require(db_.Open(config), "Cannot open database");
    {
      neug::LocalWalParser parser((path / "wal").string());
      versions_.init_ts(parser.last_ts(), 1);
    }
    cache_ =
        std::make_unique<neug::execution::LocalQueryCache>(db_.GetQueryCache());
    tables_ = triplets(db_.schema());
    logger_.open();
  }
  ~Engine() {
    logger_.close();
    db_.Close();
  }
  neug::UpdateTransaction begin() {
    auto timestamp = versions_.acquire_update_timestamp();
    return neug::UpdateTransaction(db_.graph(), allocator_, logger_, versions_,
                                   *cache_, timestamp,
                                   &db_.getFillIndexRegistry());
  }
  State read(const std::set<Vertex>& vertices) {
    neug::ReadTransaction txn(db_.graph(), versions_,
                              versions_.acquire_read_timestamp());
    neug::StorageReadInterface storage(txn.graph(), txn.timestamp());
    return capture(storage, tables_, vertices);
  }
  const neug::Schema& schema() const { return db_.schema(); }
  const std::vector<Triplet>& tables() const { return tables_; }

 private:
  neug::NeugDB db_;
  neug::Allocator allocator_;
  neug::TPVersionManager versions_;
  neug::LocalWalWriter logger_;
  std::unique_ptr<neug::execution::LocalQueryCache> cache_;
  std::vector<Triplet> tables_;
};

struct Options {
  fs::path workload, workdir, base_db;
  size_t limit = 0, abort_every = 1;
  bool recovery = false;
};

Options options(int argc, char** argv) {
  Options result;
  for (int i = 1; i < argc; ++i) {
    std::string option = argv[i];
    if (option == "--help") {
      std::cout
          << "replay_social_transactions --workload DIR --workdir NEW_DIR\n"
             "  [--base-db INITIAL_SNAPSHOT_DB] [--limit N]\n"
             "  [--abort-every N] [--verify-recovery]\n"
             "Without --base-db, load the workload's real-data fixture.\n"
             "--abort-every defaults to 1; 0 disables rollback probes.\n"
             "The base database is copied; workdir must not exist.\n";
      std::exit(0);
    }
    if (option == "--verify-recovery") {
      result.recovery = true;
      continue;
    }
    require(i + 1 < argc, "Missing value for " + option);
    std::string value = argv[++i];
    if (option == "--workload")
      result.workload = value;
    else if (option == "--workdir")
      result.workdir = value;
    else if (option == "--base-db")
      result.base_db = value;
    else if (option == "--limit" || option == "--abort-every") {
      require(!value.empty() &&
                  value.find_first_not_of("0123456789") == std::string::npos,
              "Expected nonnegative integer for " + option);
      auto number = std::stoull(value);
      if (option == "--limit")
        result.limit = number;
      else
        result.abort_every = number;
    } else
      throw std::runtime_error("Unknown option " + option);
  }
  require(!result.workload.empty() && !result.workdir.empty(),
          "--workload and --workdir are required");
  return result;
}

double micros(Clock::time_point begin, Clock::time_point end) {
  return std::chrono::duration<double, std::micro>(end - begin).count();
}

struct Stats {
  size_t committed = 0, rows = 0, explicit_aborts = 0, exception_aborts = 0;
  double transaction_us = 0, commit_us = 0;
  bool recovery_verified = false;
  std::map<std::string, size_t> kinds;
};

void summary(const fs::path& path, const Stats& stats,
             const std::string& status = "passed") {
  std::ofstream stream(path);
  require(stream.good(), "Cannot create report");
  rapidjson::OStreamWrapper wrapper(stream);
  rapidjson::Writer<rapidjson::OStreamWrapper> writer(wrapper);
  writer.StartObject();
  writer.Key("status");
  writer.String(status.c_str());
  writer.Key("committed");
  writer.Uint64(stats.committed);
  writer.Key("source_rows");
  writer.Uint64(stats.rows);
  writer.Key("explicit_abort_checks");
  writer.Uint64(stats.explicit_aborts);
  writer.Key("exception_abort_checks");
  writer.Uint64(stats.exception_aborts);
  writer.Key("transaction_us");
  writer.Double(stats.transaction_us);
  writer.Key("commit_us");
  writer.Double(stats.commit_us);
  writer.Key("recovery_verified");
  writer.Bool(stats.recovery_verified);
  writer.Key("transactions_by_kind");
  writer.StartObject();
  for (const auto& [kind, count] : stats.kinds) {
    writer.Key(kind.c_str());
    writer.Uint64(count);
  }
  writer.EndObject();
  writer.EndObject();
  stream << '\n';
}

struct InjectedFailure {};

int run(const Options& options) {
  require(fs::exists(options.workload / "manifest.json"),
          "Workload is incomplete: missing manifest.json");
  require(!fs::exists(options.workdir),
          "Workdir already exists; choose a fresh directory");
  fs::create_directories(options.workdir);
  auto database = options.workdir / "database";
  if (options.base_db.empty()) {
    initialize_fixture(options.workload, database);
  } else {
    require(fs::is_directory(options.base_db) &&
                fs::exists(options.base_db / "schema"),
            "--base-db must be a loaded NeuG initial-snapshot database");
    fs::copy(options.base_db, database, fs::copy_options::recursive);
  }

  Stats stats;
  State final_state;
  std::set<Vertex> all_touched;
  std::ofstream timing(options.workdir / "transactions.csv");
  require(timing.good(), "Cannot create timing report");
  timing << "id,kind,event_time,source_rows,transaction_us,commit_us\n";
  std::string current, current_json;
  try {
    {
      Engine engine(database);
      std::ifstream stream(options.workload / "transactions.jsonl");
      require(stream.good(), "Cannot read transactions.jsonl");
      std::string line, previous_time;
      while ((!options.limit || stats.committed < options.limit) &&
             std::getline(stream, line)) {
        auto document = parse(line);
        current_json = line;
        current = string(document, "id");
        auto kind = string(document, "kind");
        auto event_time = string(document, "event_time");
        require(event_time >= previous_time, "Transaction time order violated");
        require(integer(document, "sequence") ==
                    static_cast<int64_t>(stats.committed + 1),
                "Replay must start with sequence 1 and have no gaps");
        previous_time = event_time;
        require(document.HasMember("operations") &&
                    document["operations"].IsArray() &&
                    !document["operations"].Empty(),
                "Empty transaction");
        std::vector<Operation> ops;
        std::set<Vertex> touched;
        for (const auto& value : document["operations"].GetArray()) {
          ops.emplace_back(value);
          const auto& op = ops.back();
          if (op.is_vertex())
            touched.insert(op.vertex);
          else {
            touched.insert(op.src);
            touched.insert(op.dst);
          }
        }
        auto before = engine.read(touched);
        auto expected = expected_after(before, engine.schema(), ops);
        if (options.abort_every && stats.committed % options.abort_every == 0) {
          try {
            auto txn = engine.begin();
            for (size_t i = 0; i < std::max<size_t>(1, ops.size() / 2); ++i) {
              apply(txn, engine.tables(), ops[i]);
            }
            throw InjectedFailure{};
          } catch (const InjectedFailure&) {
            // The UpdateTransaction destructor must roll back partial work.
          }
          expect_equal(before, engine.read(touched),
                       current + " exception rollback");
          ++stats.exception_aborts;
          {
            auto txn = engine.begin();
            for (const auto& op : ops)
              apply(txn, engine.tables(), op);
            txn.Abort();
          }
          expect_equal(before, engine.read(touched),
                       current + " explicit rollback");
          ++stats.explicit_aborts;
        }
        auto start = Clock::now();
        auto txn = engine.begin();
        for (const auto& op : ops)
          apply(txn, engine.tables(), op);
        auto commit_start = Clock::now();
        require(txn.Commit(), "Commit failed");
        auto end = Clock::now();
        // Fresh read transaction: no AP read bypasses TP visibility.
        expect_equal(expected, engine.read(touched), current + " commit");
        ++stats.committed;
        stats.rows += ops.size();
        ++stats.kinds[kind];
        stats.transaction_us += micros(start, end);
        stats.commit_us += micros(commit_start, end);
        timing << current << ',' << kind << ',' << event_time << ','
               << ops.size() << ',' << micros(start, end) << ','
               << micros(commit_start, end) << '\n';
        if (options.recovery)
          all_touched.insert(touched.begin(), touched.end());
        if (stats.committed % 100 == 0) {
          std::cout << "Verified " << stats.committed
                    << " transactions through " << event_time << std::endl;
        }
      }
      require(stats.committed > 0, "No transactions replayed");
      if (!options.limit || stats.committed < options.limit)
        require(stream.eof(), "Trace read failed");
      if (options.recovery)
        final_state = engine.read(all_touched);
    }
    if (options.recovery) {
      // No final checkpoint: reopen and reconstruct committed state from WAL.
      current = "wal_recovery";
      current_json.clear();
      Engine recovered(database);
      expect_equal(final_state, recovered.read(all_touched), "WAL recovery");
      stats.recovery_verified = true;
    }
  } catch (const std::exception& error) {
    summary(options.workdir / "summary.json", stats, "failed");
    std::ofstream failure(options.workdir / "failure.txt");
    failure << current << '\n' << error.what() << '\n';
    if (!current_json.empty()) {
      std::ofstream failing_transaction(options.workdir /
                                        "failed_transaction.json");
      failing_transaction << current_json << '\n';
    }
    throw std::runtime_error(current + ": " + error.what());
  }
  summary(options.workdir / "summary.json", stats);
  std::cout << "PASS: " << stats.committed << " commits, "
            << stats.exception_aborts << " partial exception rollbacks, "
            << stats.explicit_aborts
            << " complete explicit rollbacks; WAL recovery "
            << (stats.recovery_verified ? "verified" : "not requested") << '\n';
  return 0;
}
}  // namespace social

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  FLAGS_minloglevel = 2;
  try {
    return social::run(social::options(argc, argv));
  } catch (const std::exception& error) {
    std::cerr << "FAIL: " << error.what() << '\n';
    return 1;
  }
}
