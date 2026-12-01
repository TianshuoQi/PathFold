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
// Committed WAL must identify the same parallel edge after aborted insertions
// have left physical slots that will not be present during recovery.
#include <unistd.h>

#include <algorithm>
#include <cstring>
#include <filesystem>
#include <functional>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "neug/execution/execute/query_cache.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/wal.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
}
class MemoryWal final : public neug::IWalWriter {
 public:
  std::string type() const override { return "test"; }
  void open() override {}
  void close() override {}
  bool append(const char* data, size_t length) override {
    records.emplace_back(data, length);
    return true;
  }
  std::vector<std::string> records;
};
class Fixture {
 public:
  Fixture() {
    auto path = (std::filesystem::temp_directory_path() / "neug-tp-wal-occurrence-XXXXXX").string();
    require(mkdtemp(path.data()) != nullptr, "mkdtemp failed");
    directory = path;
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_after_recovery = false;
    require(db.Open(config), "database open failed");
    connection = db.Connect();
    for (const auto* query :
         {"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
          "CREATE NODE TABLE B(id INT64 PRIMARY KEY, n INT64 DEFAULT 0)",
          "CREATE REL TABLE R(FROM A TO B, created TIMESTAMP)",
          "CREATE REL TABLE S(FROM A TO B, value INT64, spare INT64)",
          "CREATE (:A {id:1}),(:B {id:2})",
          "MATCH(a:A),(b:B) CREATE(a)-[:R "
          "{created:TIMESTAMP('2010-01-01')}]->(b),"
          "(a)-[:R {created:TIMESTAMP('2011-01-01')}]->(b)",
          "MATCH(a:A),(b:B) CREATE(a)-[:S {value:10,spare:1}]->(b),"
          "(a)-[:S {value:20,spare:2}]->(b)",
          "FILL B(n) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,count(a))"}) {
      auto result = connection->Query(query);
      require(static_cast<bool>(result),
              result ? "" : result.error().ToString());
    }
    db.RefreshFillRegistry();
    a = db.schema().get_vertex_label_id("A");
    b = db.schema().get_vertex_label_id("B");
    r = db.schema().get_edge_label_id("R");
    s = db.schema().get_edge_label_id("S");
    versions.init_ts(0, 1);
    cache =
        std::make_unique<neug::execution::LocalQueryCache>(db.GetQueryCache());
  }
  ~Fixture() {
    connection.reset();
    db.Close();
    std::filesystem::remove_all(directory);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action,
                   bool commit) {
    neug::UpdateTransaction tx(db.graph(), allocator, wal, versions, *cache,
                               versions.acquire_update_timestamp(),
                               &db.getFillIndexRegistry());
    action(tx);
    if (commit)
      require(tx.Commit(), "commit failed");
    else
      tx.Abort();
  }
  std::vector<std::string> snapshot(neug::timestamp_t ts) {
    std::vector<std::string> result;
    for (auto edge : {r, s}) {
      for (bool outgoing : {true, false}) {
        auto view =
            outgoing ? db.graph().GetGenericOutgoingGraphView(a, b, edge, ts)
                     : db.graph().GetGenericIncomingGraphView(b, a, edge, ts);
        auto adjacent = view.get_edges(0);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
          std::string row = std::to_string(edge) + ":" +
                            std::to_string(outgoing) + ":" +
                            std::to_string(it.get_vertex());
          for (size_t col = 0;
               col < db.schema().get_edge_properties(a, b, edge).size(); ++col)
            row += ":" + db.graph()
                             .GetEdgeDataAccessor(a, b, edge, col)
                             .get_data(it)
                             .to_string();
          result.push_back(std::move(row));
        }
      }
    }
    result.push_back(
        "count:" +
        db.graph().GetVertexPropertyColumn(b, "n")->get(0).to_string());
    std::sort(result.begin(), result.end());
    return result;
  }
  std::string directory;
  neug::NeugDB db;
  std::shared_ptr<neug::Connection> connection;
  neug::Allocator allocator{neug::MemoryStrategy::kMemoryOnly, ""};
  neug::TPVersionManager versions;
  MemoryWal wal;
  std::unique_ptr<neug::execution::LocalQueryCache> cache;
  neug::label_t a{}, b{}, r{}, s{};
};
neug::Property date(const char* text) {
  return neug::Property::from_datetime(neug::DateTime(text));
}
}  // namespace

int main() {
  try {
    Fixture original, recovered;
    auto insert = [&](neug::UpdateTransaction& tx) {
      require(tx.AddEdge(original.a, 0, original.b, 0, original.r,
                         {date("2012-01-01")}),
              "insert R failed");
      require(tx.AddEdge(original.a, 0, original.b, 0, original.s,
                         {neug::Property::from_int64(30),
                          neug::Property::from_int64(3)}),
              "insert S failed");
    };
    original.transaction(insert, false);
    original.transaction(insert, false);
    original.transaction(insert, true);
    original.transaction(insert, false);
    original.transaction(
        [&](neug::UpdateTransaction& tx) {
          for (auto edge : {original.r, original.s}) {
            auto adjacent =
                tx.GetGenericOutgoingGraphView(original.a, original.b, edge)
                    .get_edges(0);
            int32_t last = -1;
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
              last = it.get_offset();
            const auto value = edge == original.r
                                   ? date("2014-01-01")
                                   : neug::Property::from_int64(35);
            if (edge == original.s) {
              require(tx.UpdateEdgePropertyBatch(original.a, original.b, edge,
                                                 0, {{0, 0, last, value}}, 2),
                      "update batch physical occurrence failed");
            } else {
              require(tx.UpdateEdgeProperty(original.a, 0, original.b, 0, edge,
                                            last, -1, 0, value),
                      "update physical occurrence failed");
            }
          }
        },
        true);
    original.transaction(
        [&](neug::UpdateTransaction& tx) {
          for (auto edge : {original.r, original.s}) {
            auto adjacent =
                tx.GetGenericOutgoingGraphView(original.a, original.b, edge)
                    .get_edges(0);
            auto it = adjacent.begin();
            ++it;
            if (edge == original.s) {
              // The last live edge follows aborted physical slots. Exercise
              // the physical batch API against a fresh WAL replay baseline.
              int32_t last_offset = -1;
              for (auto live = adjacent.begin(); live != adjacent.end(); ++live)
                last_offset = live.get_offset();
              require(tx.BatchDeleteEdges(original.a, original.b, edge,
                                          {{0, last_offset}}, {{0, -1}}).ok(),
                      "delete physical batch occurrence failed");
            } else {
              require(tx.DeleteEdge(original.a, 0, original.b, 0, edge,
                                    it.get_offset(), -1),
                      "delete second occurrence failed");
            }
          }
        },
        true);
    neug::timestamp_t last = 0;
    for (auto& record : original.wal.records) {
      neug::WalHeader header;
      std::memcpy(&header, record.data(), sizeof(header));
      neug::UpdateTransaction::IngestWal(
          recovered.db.graph(), recovered.directory, header.timestamp,
          record.data() + sizeof(header), header.length, recovered.allocator);
      last = header.timestamp;
    }
    const auto expected = original.snapshot(last);
    const auto actual = recovered.snapshot(last);
    require(expected == actual,
            "recovered graph or materialized COUNT differs");
    require(expected.size() == 9,
            "expected two surviving edges per type and direction");
    require(original.db.graph()
                    .GetVertexPropertyColumn(original.b, "n")
                    ->get(0)
                    .as_int64() == 2,
            "maintained COUNT should be two");
    std::cout
        << "PASS: aborted slots, parallel edges, temporal/unbundled updates, "
           "deletes, and maintained COUNT survive committed WAL replay\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
