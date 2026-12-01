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
// A multi-row unbundled edge-property batch over parallel edges, several
// sources and destinations, after aborted insertions left physical slots,
// must log occurrences that WAL replay maps back to the same edges. The
// snapshot keeps adjacency order, so swapping two parallel occurrences fails.
#include <unistd.h>

#include <cstring>
#include <filesystem>
#include <functional>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/execution/execute/query_cache.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/wal.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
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
constexpr neug::vid_t kSources = 3, kDestinations = 2;
class Fixture {
 public:
  Fixture() {
    auto path = (std::filesystem::temp_directory_path() / "neug-tp-edge-batch-XXXXXX").string();
    require(mkdtemp(path.data()) != nullptr, "mkdtemp failed");
    directory = path;
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_after_recovery = false;
    require(db.Open(config), "database open failed");
    connection = db.Connect();
    std::vector<std::string> setup{
        "CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE S(FROM A TO B, value INT64, spare INT64)",
        "CREATE (:A {id:1}),(:A {id:2}),(:A {id:3}),(:B {id:1}),(:B {id:2})"};
    // Two parallel edges per endpoint pair.
    for (int round = 0; round < 2; ++round)
      setup.push_back("MATCH (a:A),(b:B) CREATE (a)-[:S {value: a.id * 10 + b.id, spare: " +
                      std::to_string(round) + "}]->(b)");
    for (const auto& query : setup) {
      auto result = connection->Query(query);
      require(static_cast<bool>(result), result ? "" : result.error().ToString());
    }
    a = db.schema().get_vertex_label_id("A");
    b = db.schema().get_vertex_label_id("B");
    s = db.schema().get_edge_label_id("S");
    versions.init_ts(0, 1);
    cache = std::make_unique<neug::execution::LocalQueryCache>(db.GetQueryCache());
  }
  ~Fixture() {
    connection.reset();
    db.Close();
    std::filesystem::remove_all(directory);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action, bool commit) {
    neug::UpdateTransaction tx(db.graph(), allocator, wal, versions, *cache,
                               versions.acquire_update_timestamp(), &db.getFillIndexRegistry());
    action(tx);
    if (commit)
      require(tx.Commit(), "commit failed");
    else
      tx.Abort();
  }
  // Adjacency order per vertex and direction; the oid identifies the vertex.
  std::vector<std::string> snapshot(neug::timestamp_t ts) {
    std::vector<std::string> result;
    for (bool outgoing : {true, false}) {
      for (neug::vid_t v = 0; v < (outgoing ? kSources : kDestinations); ++v) {
        auto view = outgoing ? db.graph().GetGenericOutgoingGraphView(a, b, s, ts)
                             : db.graph().GetGenericIncomingGraphView(b, a, s, ts);
        auto adjacent = view.get_edges(v);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
          std::string row = std::to_string(outgoing) + ":" +
                            db.graph().GetOid(outgoing ? a : b, v, ts).to_string() + "->" +
                            db.graph().GetOid(outgoing ? b : a, it.get_vertex(), ts).to_string();
          for (size_t col = 0; col < 2; ++col)
            row += ":" + db.graph().GetEdgeDataAccessor(a, b, s, col).get_data(it).to_string();
          result.push_back(std::move(row));
        }
      }
    }
    return result;
  }
  std::string directory;
  neug::NeugDB db;
  std::shared_ptr<neug::Connection> connection;
  neug::Allocator allocator{neug::MemoryStrategy::kMemoryOnly, ""};
  neug::TPVersionManager versions;
  MemoryWal wal;
  std::unique_ptr<neug::execution::LocalQueryCache> cache;
  neug::label_t a{}, b{}, s{};
};
}  // namespace

int main() {
  try {
    Fixture original, recovered;
    int64_t next = 100;
    auto insert = [&](neug::UpdateTransaction& tx) {
      for (neug::vid_t src = 0; src < kSources; ++src)
        for (neug::vid_t dst = 0; dst < kDestinations; ++dst)
          require(tx.AddEdge(original.a, src, original.b, dst, original.s,
                             {neug::Property::from_int64(next++), neug::Property::from_int64(9)}),
                  "insert S failed");
    };
    original.transaction(insert, false);  // aborted physical slots
    original.transaction(insert, true);   // a third parallel edge per pair
    original.transaction(insert, false);
    // Update every `stride`-th live occurrence (all of them for stride 1) in
    // one batch per column; values are distinct per occurrence.
    auto update = [&](int32_t column, int stride) {
      original.transaction(
          [&](neug::UpdateTransaction& tx) {
            std::vector<std::tuple<neug::vid_t, neug::vid_t, int32_t, neug::Property>> rows;
            int k = 0;
            for (neug::vid_t src = 0; src < kSources; ++src) {
              auto adjacent = tx.GetGenericOutgoingGraphView(original.a, original.b, original.s)
                                  .get_edges(src);
              for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
                if (k++ % stride == 0)
                  rows.emplace_back(src, it.get_vertex(), it.get_offset(),
                                    neug::Property::from_int64(next++));
            }
            require(rows.size() > 2, "batch too small");
            require(tx.UpdateEdgePropertyBatch(original.a, original.b, original.s, column, rows, 2),
                    "edge property batch failed");
          },
          true);
    };
    update(0, 1);
    original.transaction(insert, false);
    update(1, 2);
    update(0, 3);
    // Batch deletes mixing pairs that occur once (batched ordinals) and
    // twice (sequential ordinals), in endpoint and physical form.
    original.transaction(
        [&](neug::UpdateTransaction& tx) {
          require(tx.BatchDeleteEdges(original.a, original.b, original.s,
                                      std::vector<std::tuple<neug::vid_t, neug::vid_t>>{
                                          {0, 0}, {1, 1}, {2, 0}, {2, 0}})
                      .ok(),
                  "endpoint batch delete failed");
        },
        true);
    original.transaction(insert, false);
    original.transaction(
        [&](neug::UpdateTransaction& tx) {
          std::vector<std::pair<neug::vid_t, int32_t>> oe, ie;
          auto pick = [&](neug::vid_t src, neug::vid_t dst, int occurrence) {
            auto adjacent =
                tx.GetGenericOutgoingGraphView(original.a, original.b, original.s).get_edges(src);
            for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
              if (it.get_vertex() == dst && occurrence-- == 0) {
                oe.emplace_back(src, it.get_offset());
                ie.emplace_back(dst, -1);
                return;
              }
            throw std::runtime_error("occurrence to delete not found");
          };
          pick(1, 0, 0);
          pick(1, 0, 2);
          pick(0, 1, 1);
          require(tx.BatchDeleteEdges(original.a, original.b, original.s, oe, ie).ok(),
                  "physical batch delete failed");
        },
        true);
    update(1, 1);
    neug::timestamp_t last = 0;
    for (auto& record : original.wal.records) {
      neug::WalHeader header;
      std::memcpy(&header, record.data(), sizeof(header));
      neug::UpdateTransaction::IngestWal(recovered.db.graph(), recovered.directory, header.timestamp,
                                         record.data() + sizeof(header), header.length,
                                         recovered.allocator);
      last = header.timestamp;
    }
    const auto expected = original.snapshot(last);
    const auto actual = recovered.snapshot(last);
    require(expected.size() == 2 * (kSources * kDestinations * 3 - 7), "expected 11 surviving edges");
    if (expected != actual) {
      for (size_t i = 0; i < expected.size(); ++i)
        std::cerr << expected[i] << "  |  " << (i < actual.size() ? actual[i] : "<none>") << '\n';
      throw std::runtime_error("recovered parallel occurrences differ (adjacency order)");
    }
    std::cout << "PASS: multi-row unbundled edge batches over parallel edges and aborted slots "
                 "replay to the same occurrences\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
