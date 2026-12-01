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
// Source freshness barriers must avoid dependency ordering when no source is
// dirty, while preserving real cascading refresh and transaction semantics.
#include <gtest/gtest.h>

#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <iostream>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/update_transaction.h"

// Test-binary-only observability. The companion GDB script counts calls to the
// existing dependency-ordering function during these phases. No production
// counter, exported testing API, or timing threshold is required.
volatile int neug_source_refresh_test_phase = 0;

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

struct Phase {
  explicit Phase(int value) { neug_source_refresh_test_phase = value; }
  ~Phase() { neug_source_refresh_test_phase = 0; }
};

class SourceRefreshFastPath : public ::testing::Test {
 protected:
  using Rows = std::vector<std::vector<int64_t>>;

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open source-refresh fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* value = std::getenv("NEUG_DISABLE_INDEX_REWRITE")) previousRewrite = value;
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-source-refresh-fastpath-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create fixture directory");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* query : {
        "CREATE NODE TABLE A(id INT64 PRIMARY KEY,value INT64 DEFAULT 100,present BOOL DEFAULT false)",
        "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE W(id INT64 PRIMARY KEY,x INT64)",
        "CREATE REL TABLE R(FROM A TO W)",
        "CREATE REL TABLE S(FROM W TO B)",
        "CREATE REL TABLE K(FROM A TO B,value INT64 DEFAULT 50,present BOOL DEFAULT false,spare INT64 DEFAULT 0)",
        "CREATE(:A {id:1}),(:A {id:2}),(:A {id:3}),(:B {id:1}),(:B {id:2})",
        "CREATE(:W {id:1,x:3}),(:W {id:2,x:7})",
        "MATCH(a:A),(w:W) WHERE a.id=w.id CREATE(a)-[:R]->(w)",
        "MATCH(w:W),(b:B) WHERE w.id=b.id CREATE(w)-[:S]->(b)",
        "MATCH(a:A),(b:B) WHERE a.id=b.id OR (a.id=3 AND b.id=1) CREATE(a)-[:K]->(b)"})
      execute(query);
  }
  void TearDown() override {
    neug_source_refresh_test_phase = 0;
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (previousRewrite) setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewrite->c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void execute(const std::string& query) {
    const auto result = connection->Query(query);
    require(static_cast<bool>(result), query + (result ? "" : "\n" + result.error().ToString()));
  }
  Rows rows(const std::string& query) {
    const auto result = connection->Query(query, "read");
    require(static_cast<bool>(result), query + (result ? "" : "\n" + result.error().ToString()));
    Rows values;
    const auto& response = result.value().response();
    for (size_t row = 0; row < response.row_count(); ++row) {
      std::vector<int64_t> record;
      for (int col = 0; col < response.arrays_size(); ++col) {
        const auto& array = response.arrays(col);
        require(array.has_int64_array() || array.has_bool_array(), "Expected integer/bool row");
        record.push_back(array.has_int64_array() ? array.int64_array().values(row)
                                                : array.bool_array().values(row));
      }
      values.push_back(std::move(record));
    }
    return values;
  }
  neug::FillIndexMaintenanceRegistry& registry() { return db->getFillIndexRegistry(); }
  void installChain() {
    // K is a source-query REL-property producer. A consumes K.value and
    // K.present, so OrderMaintainersForMutation has a real dependency edge.
    edgeSource = "MATCH(a:A)-[:K]->(b:B),(a)-[:R]->(w:W)-[:S]->(b) "
                 "WITH a,b,MIN(w.x) AS n RETURN a.id,b.id,n+1,true";
    nodeSource = "MATCH(a:A)-[k:K]->(:B) WHERE k.present "
                 "WITH a,MIN(k.value) AS n RETURN a.id,n+10,true";
    execute("FILL K(value,present) FROM (" + edgeSource + ")");
    execute("FILL A(value,present) FROM (" + nodeSource + ")");
    require(registry().HasSourceIndexes(), "Fixture must contain source-query maintainers");
    check();
  }
  void check(int64_t first = 4, bool firstPresent = true) {
    const Rows expectedEdges{{1,1,firstPresent ? first : 50,firstPresent}, {2,2,8,1}, {3,1,50,0}};
    const Rows expectedNodes{{1,firstPresent ? first+10 : 100,firstPresent}, {2,18,1}, {3,100,0}};
    EXPECT_EQ(rows("MATCH(a:A)-[k:K]->(b:B) RETURN a.id,b.id,k.value,k.present ORDER BY a.id,b.id"), expectedEdges);
    EXPECT_EQ(rows("MATCH(a:A) RETURN a.id,a.value,a.present ORDER BY a.id"), expectedNodes);
    Rows edgeGroups{{2,2,8,1}}, nodeGroups{{2,18,1}};
    if (firstPresent) {
      edgeGroups.insert(edgeGroups.begin(), {1,1,first,1});
      nodeGroups.insert(nodeGroups.begin(), {1,first+10,1});
    }
    EXPECT_EQ(rows(edgeSource + " ORDER BY a.id,b.id"), edgeGroups);
    EXPECT_EQ(rows(nodeSource + " ORDER BY a.id"), nodeGroups);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& change, bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      change(txn);
      if (commit) require(txn.Commit(), "Source-refresh transaction commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void changeSource(neug::UpdateTransaction& txn, int64_t next) {
    const auto w = txn.schema().get_vertex_label_id("W");
    const auto a = txn.schema().get_vertex_label_id("A");
    neug::vid_t witness, anchor;
    require(txn.GetVertexIndex(w,neug::Property::from_int64(1),witness), "Missing W");
    require(txn.GetVertexIndex(a,neug::Property::from_int64(1),anchor), "Missing A");
    const auto sourceColumn = txn.schema().get_vertex_schema(w)->get_property_index("x");
    const auto targetColumn = txn.schema().get_vertex_schema(a)->get_property_index("value");
    require(txn.UpdateVertexProperty(w,witness,sourceColumn,neug::Property::from_int64(next)), "Source update failed");
    EXPECT_EQ(txn.GetVertexProperty(a,anchor,targetColumn).as_int64(), next+11)
        << "The downstream NODE must be fresh before the transaction commits";
  }
  std::string directory, edgeSource, nodeSource;
  std::optional<std::string> previousRewrite;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(SourceRefreshFastPath, UnrelatedRealEdgeWritesLeaveCleanSourcesUnscheduled) {
  installChain();
  registry().ResetMaintenanceTiming();
  {
    Phase clean(1);
    for (int iteration = 0; iteration < 4; ++iteration)
      execute("MATCH(:A)-[k:K]->(:B) SET k.spare=k.spare+1");
    check();
  }
  EXPECT_EQ(registry().GetMaintenanceTiming().source_refreshes,0);
  EXPECT_EQ(rows("MATCH(a:A)-[k:K]->(b:B) RETURN a.id,b.id,k.spare ORDER BY a.id,b.id"),
            (Rows{{1,1,4},{2,2,4},{3,1,4}}));
}

TEST_F(SourceRefreshFastPath, DirtyRelationProducerCascadesAndMissingGroupResetsDefaults) {
  installChain();
  registry().ResetMaintenanceTiming();
  {
    Phase dirty(2);
    execute("MATCH(w:W {id:1}) SET w.x=-5");
    check(-4);
    execute("MATCH(a:A {id:1})-[r:R]->(:W) DELETE r");
    check(0,false);
  }
  EXPECT_GT(registry().GetMaintenanceTiming().source_refreshes,0);
  execute("MATCH(a:A {id:1}),(w:W {id:1}) CREATE(a)-[:R]->(w)");
  check(-4);
}

TEST_F(SourceRefreshFastPath, AbortRepairsDependencyChainAndCommitRemainsVisibleAfterReopen) {
  installChain();
  registry().ResetMaintenanceTiming();
  {
    Phase dirty(3);
    transaction([&](auto& txn) { changeSource(txn,11); },false);
    check();
    EXPECT_GT(registry().GetMaintenanceTiming().source_full_refreshes,0)
        << "Abort invalidates source initialization; a clean shortcut must not suppress repair";
    transaction([&](auto& txn) { changeSource(txn,11); },true);
    check(12);
  }
  connection.reset();
  db->CreateFinalCheckpoint();
  db->Close();
  open();
  check(12);
}

TEST_F(SourceRefreshFastPath, NewlyRebuiltUninitializedSourcesStillRunFullRefresh) {
  installChain();
  registry().ResetMaintenanceTiming();
  {
    Phase uninitialized(4);
    db->RefreshFillRegistry();
    check();
  }
  EXPECT_GT(registry().GetMaintenanceTiming().source_full_refreshes,0);
  registry().InvalidateSourceQueries();
  registry().ResetMaintenanceTiming();
  {
    Phase dirty(2);
    check();
  }
  EXPECT_GT(registry().GetMaintenanceTiming().source_full_refreshes,0);
}

TEST_F(SourceRefreshFastPath, CleanRefreshLoopProvidesBoundedMicrobenchmark) {
  installChain();
  const auto* configured = std::getenv("NEUG_SOURCE_REFRESH_BENCH_ITERATIONS");
  const int iterations = configured ? std::stoi(configured) : 32;
  require(iterations >= 1 && iterations <= 100000, "Benchmark iterations must be in [1,100000]");
  const auto* extraConfigured = std::getenv("NEUG_SOURCE_REFRESH_BENCH_EXTRA_INDEXES");
  const int extraIndexes = extraConfigured ? std::stoi(extraConfigured) : 0;
  require(extraIndexes >= 0 && extraIndexes <= 42, "Extra source indexes must be in [0,42]");
  for (int index = 0; index < extraIndexes; ++index) {
    const auto value = "extra" + std::to_string(index);
    const auto present = "present" + std::to_string(index);
    execute("ALTER TABLE A ADD " + value + " INT64 DEFAULT 0");
    execute("ALTER TABLE A ADD " + present + " BOOL DEFAULT false");
    execute("FILL A(" + value + "," + present + ") FROM (MATCH(a:A)-[:R]->(w:W) "
            "WITH a,MIN(w.x) AS n RETURN a.id,n+1,true)");
  }
  check();
  registry().ResetMaintenanceTiming();
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::EmbeddedTransaction mutation(db->graph(),allocator,db->GetQueryCache(),&registry());
  const auto started = std::chrono::steady_clock::now();
  {
    Phase clean(1);
    for (int iteration = 0; iteration < iterations; ++iteration)
      registry().RefreshSourceQueries(db->graph(),mutation.transaction.timestamp(),
                                      allocator,&mutation.transaction,true);
  }
  const auto nanoseconds = std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::steady_clock::now()-started).count();
  require(mutation.transaction.Commit(), "Empty microbenchmark transaction failed");
  EXPECT_EQ(registry().GetMaintenanceTiming().source_refreshes,0);
  check();
  std::cout << "SOURCE_REFRESH_MICROBENCH {\"iterations\":" << iterations
            << ",\"source_indexes\":" << (2+extraIndexes)
            << ",\"threads\":1,\"elapsed_ns\":" << nanoseconds << "}" << std::endl;
}
}  // namespace
