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
// Reusing a clean source validation must not reuse physical bindings, forget
// unsafe carrier keys, or bypass materialization/transaction lifecycle checks.
#include <gtest/gtest.h>

#include <atomic>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/update_transaction.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) {
    throw std::runtime_error(message);
  }
}

class SourceInitializationReuse : public ::testing::Test {
 protected:
  using Rows = std::vector<std::vector<int64_t>>;
  struct IndexState {
    std::string name;
    std::string rowCount;
    std::shared_ptr<std::atomic<bool>> ready;
  };

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open source-initialization fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    for (const auto* key : {"NEUG_DISABLE_INDEX_REWRITE",
                            "NEUG_TEST_FAIL_SOURCE_REFRESH"}) {
      const auto* previous = std::getenv(key);
      environment[key] = previous ? std::optional<std::string>(previous)
                                  : std::nullopt;
    }
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-source-initialization-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* statement : {
        "CREATE NODE TABLE A(id INT64 PRIMARY KEY,spare INT64 DEFAULT 31,value INT64 DEFAULT 17,present BOOL DEFAULT false)",
        "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE W(id INT64 PRIMARY KEY,spare INT64 DEFAULT 13,amount INT64)",
        "CREATE NODE TABLE W2(id INT64 PRIMARY KEY,amount INT64)",
        "CREATE NODE TABLE Unrelated(id INT64 PRIMARY KEY,value INT64 DEFAULT 43,present BOOL DEFAULT false)",
        "CREATE REL TABLE R(FROM A TO W)",
        "CREATE REL TABLE S(FROM W TO B)",
        "CREATE REL TABLE K(FROM A TO B,tag INT64 DEFAULT 1,value INT64 DEFAULT 91,present BOOL DEFAULT false)",
        "CREATE(:A {id:1}),(:A {id:2}),(:A {id:3})",
        "CREATE(:B {id:1}),(:B {id:2})",
        "CREATE(:W {id:1,amount:2}),(:W {id:2,amount:4}),(:W {id:3,amount:8})",
        "CREATE(:W2 {id:1,amount:-3})",
        "CREATE(:Unrelated {id:1})",
        "MATCH(a:A),(w:W) WHERE (a.id=1 AND w.id<=2) OR (a.id=2 AND w.id=3) CREATE(a)-[:R]->(w)",
        "MATCH(a:A {id:1}),(w:W {id:1}) CREATE(a)-[:R]->(w)",
        "MATCH(w:W),(b:B) WHERE (w.id<=2 AND b.id=1) OR (w.id=3 AND b.id=2) CREATE(w)-[:S]->(b)",
        "MATCH(a:A),(b:B) WHERE (a.id=1 AND b.id=1) OR (a.id=2 AND b.id=2) OR (a.id=3 AND b.id=1) CREATE(a)-[:K]->(b)"}) {
      execute(statement);
    }
  }
  void TearDown() override {
    connection.reset();
    if (db) {
      db->Close();
    }
    db.reset();
    if (!directory.empty()) {
      std::filesystem::remove_all(directory);
    }
    for (const auto& [key, value] : environment) {
      if (value) {
        setenv(key.c_str(), value->c_str(), 1);
      } else {
        unsetenv(key.c_str());
      }
    }
  }
  void execute(const std::string& query) {
    const auto result = connection->Query(query);
    require(static_cast<bool>(result), query +
        (result ? "" : "\n" + result.error().ToString()));
  }
  Rows rows(const std::string& query) {
    const auto result = connection->Query(query, "read");
    require(static_cast<bool>(result), query +
        (result ? "" : "\n" + result.error().ToString()));
    const auto& response = result.value().response();
    Rows output;
    for (size_t row = 0; row < response.row_count(); ++row) {
      std::vector<int64_t> values;
      for (int col = 0; col < response.arrays_size(); ++col) {
        const auto& array = response.arrays(col);
        require(array.has_int64_array() || array.has_bool_array(),
                "Fixture expected INT64 or BOOL output");
        values.push_back(array.has_int64_array()
                             ? array.int64_array().values(row)
                             : array.bool_array().values(row));
      }
      output.push_back(std::move(values));
    }
    return output;
  }
  neug::FillIndexMaintenanceRegistry& registry() {
    return db->getFillIndexRegistry();
  }
  neug::catalog::Catalog* catalog() {
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db->GetPlanner().get());
    require(planner != nullptr, "Fixture requires GOpt catalog");
    return planner->getMetadataManager()->getCatalog();
  }
  neug::transaction::Transaction* catalogTransaction() {
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db->GetPlanner().get());
    require(planner != nullptr, "Fixture requires GOpt transaction");
    return planner->getClientContext()->getTransaction();
  }
  IndexState index(const std::string& table) {
    std::vector<IndexState> matches;
    for (const auto* entry : catalog()->getExtendedIndexEntries(catalogTransaction())) {
      if (!entry->isLoaded() || !registry().IsIndexRegistered(entry->getName())) {
        continue;
      }
      const auto& aux = entry->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
      if (aux.getTableName() != table) {
        continue;
      }
      require(aux.requiresSourceRecompute(), "Fixture must use source refresh");
      matches.push_back({entry->getName(), aux.getRowCountColumn(),
                         aux.getRewriteState()});
    }
    require(matches.size() == 1, "Expected exactly one active source index for " + table);
    return matches.front();
  }
  std::shared_ptr<neug::PatternMaterializedIndex> maintainer(const std::string& table) {
    const auto& schema = db->schema();
    for (const auto& item : registry().GetMaintainersCached(
             schema.get_edge_label_id("R"), schema.get_vertex_label_id("A"),
             schema.get_vertex_label_id("W"))) {
      if (item->target_name().starts_with(table + "(")) {
        return item;
      }
    }
    throw std::runtime_error("Missing cached physical subscription for " + table);
  }
  neug::FillMaintenanceTiming timing(const std::string& table) {
    return registry().GetMaintenanceTimingForIndex(index(table).name);
  }
  void installNode(const std::string& source = "") {
    nodeSource = source.empty() ?
        "MATCH(a:A)-[:R]->(w:W) WITH a,MIN(w.amount) AS n RETURN a.id,n+1,true" : source;
    execute("FILL A(value,present) FROM (" + nodeSource + ")");
    require(!index("A").rowCount.empty(), "Missing private row-presence state");
  }
  void installEdge() {
    edgeSource = "MATCH(a:A)-[:K]->(b:B),(a)-[:R]->(w:W)-[:S]->(b) "
                 "WITH a,b,MIN(w.amount) AS n RETURN a.id,b.id,n+1,true";
    execute("FILL K(value,present) FROM (" + edgeSource + ")");
  }
  void checkNode(int64_t first = 3, bool firstPresent = true,
                 int64_t second = 9, bool secondPresent = true) {
    EXPECT_EQ(rows("MATCH(a:A) RETURN a.id,a.value,a.present ORDER BY a.id"),
              (Rows{{1, firstPresent ? first : 17, firstPresent},
                    {2, secondPresent ? second : 17, secondPresent}, {3,17,0}}));
    Rows source;
    if (firstPresent) {
      source.push_back({1,first,1});
    }
    if (secondPresent) {
      source.push_back({2,second,1});
    }
    EXPECT_EQ(rows(nodeSource + " ORDER BY a.id"), source);
    const auto label = db->schema().get_vertex_label_id("A");
    const auto state = index("A");
    const auto column = db->schema().get_vertex_schema(label)->get_property_index(state.rowCount);
    for (const auto& [key, expected] :
         std::vector<std::pair<int64_t, int64_t>>{{1,firstPresent},{2,secondPresent},{3,0}}) {
      neug::vid_t lid;
      // These three carriers are never deleted; read their live stored state.
      require(db->graph().get_lid(label, neug::Property::from_int64(key), lid,
                                  neug::MAX_TIMESTAMP),
              "Missing live carrier for private-state check");
      EXPECT_EQ(db->graph().GetVertexPropertyColumn(label, column)->get_prop(lid).as_int64(),
                expected);
    }
  }
  void checkEdge(int64_t first = 3, bool firstPresent = true,
                 int64_t second = 9, bool secondPresent = true) {
    EXPECT_EQ(rows("MATCH(a:A)-[k:K]->(b:B) RETURN a.id,b.id,k.value,k.present ORDER BY a.id,b.id"),
              (Rows{{1,1,firstPresent ? first : 91,firstPresent},
                    {2,2,secondPresent ? second : 91,secondPresent}, {3,1,91,0}}));
    Rows source;
    if (firstPresent) {
      source.push_back({1,1,first,1});
    }
    if (secondPresent) {
      source.push_back({2,2,second,1});
    }
    EXPECT_EQ(rows(edgeSource + " ORDER BY a.id,b.id"), source);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& change,
                   bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      change(txn);
      if (commit) {
        require(txn.Commit(), "Fixture commit failed");
      } else {
        txn.Abort();
      }
      service->Stop();
    }
    connection = db->Connect();
  }
  void amount(int64_t witness, int64_t value, bool commit) {
    transaction([&](auto& txn) {
      const auto label = txn.schema().get_vertex_label_id("W");
      neug::vid_t lid;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(witness), lid),
              "Missing witness");
      const auto property = txn.schema().get_vertex_schema(label)->get_property_index("amount");
      require(txn.UpdateVertexProperty(label,lid,property,neug::Property::from_int64(value)),
              "Cannot update witness");
    }, commit);
  }
  void membership(int64_t carrier, int64_t witness, bool add, bool commit) {
    transaction([&](auto& txn) {
      const auto a = txn.schema().get_vertex_label_id("A");
      const auto w = txn.schema().get_vertex_label_id("W");
      const auto r = txn.schema().get_edge_label_id("R");
      neug::vid_t source, destination;
      require(txn.GetVertexIndex(a,neug::Property::from_int64(carrier),source), "Missing A");
      require(txn.GetVertexIndex(w,neug::Property::from_int64(witness),destination), "Missing W");
      require(add ? txn.AddEdge(a,source,w,destination,r,{})
                  : txn.DeleteEdges(a,source,w,destination,r), "Cannot change R");
    }, commit);
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    registry().ResetMaintenanceTiming();
    open();
  }

  std::string directory, nodeSource, edgeSource;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
  std::map<std::string,std::optional<std::string>> environment;
};

TEST_F(SourceInitializationReuse, UnrelatedSchemaReusesValidationButRebuildsPhysicalObjects) {
  installNode();
  installEdge();
  checkNode();
  checkEdge();
  for (const auto* ddl : {"ALTER TABLE Unrelated ADD spare INT64 DEFAULT 37",
                          "CREATE REL TABLE Other(FROM Unrelated TO Unrelated)",
                          "ALTER TABLE Unrelated ADD another INT64 DEFAULT 41"}) {
    SCOPED_TRACE(ddl);
    const auto oldNode = maintainer("A");
    const auto oldEdge = maintainer("K");
    const auto oldNodeState = index("A").ready;
    const auto oldEdgeState = index("K").ready;
    registry().ResetMaintenanceTiming();
    execute(ddl);
    EXPECT_NE(maintainer("A").get(), oldNode.get());
    EXPECT_NE(maintainer("K").get(), oldEdge.get());
    EXPECT_NE(index("A").ready.get(), oldNodeState.get());
    EXPECT_NE(index("K").ready.get(), oldEdgeState.get());
    for (const auto* table : {"A", "K"}) {
      const auto observed = timing(table);
      EXPECT_EQ(observed.source_initialization_reuses, 1) << table;
      EXPECT_EQ(observed.source_full_refreshes, 0) << table;
      EXPECT_EQ(observed.source_rows_evaluated, 0) << table;
      EXPECT_TRUE(index(table).ready->load()) << table;
    }
    checkNode();
    checkEdge();
  }
  // Cached AP DELETE subscriptions must already point to the new maintainers.
  execute("MATCH(a:A {id:2})-[r:R]->() DELETE r");
  checkNode(3,true,0,false);
  checkEdge(3,true,0,false);
}

TEST_F(SourceInitializationReuse, TwoUnsafeCarrierKeysSurviveNewAuxAndKeyedRepair) {
  execute("MATCH(a:A),(b:B) WHERE (a.id=1 AND b.id=1) OR (a.id=2 AND b.id=2) "
          "CREATE(a)-[:K {tag:2}]->(b)");
  installEdge();
  const auto oldState = index("K").ready;
  ASSERT_FALSE(oldState->load());
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE Unrelated ADD duplicate_guard INT64 DEFAULT 0");
  const auto newState = index("K").ready;
  EXPECT_NE(newState.get(),oldState.get());
  EXPECT_FALSE(newState->load());
  EXPECT_EQ(timing("K").source_initialization_reuses,1);
  EXPECT_EQ(timing("K").source_full_refreshes,0);
  registry().ResetMaintenanceTiming();
  execute("MATCH(a:A {id:1})-[k:K {tag:2}]->() DELETE k");
  EXPECT_FALSE(index("K").ready->load())
      << "Repairing A=1 must not forget the independently unsafe A=2 key";
  EXPECT_EQ(timing("K").source_full_refreshes,0);
  EXPECT_GT(timing("K").source_rows_evaluated,0);
  execute("MATCH(a:A {id:2})-[k:K {tag:2}]->() DELETE k");
  EXPECT_TRUE(index("K").ready->load());
  checkEdge();
  // The detached old aux must not receive the new maintainer's later verdict.
  EXPECT_FALSE(oldState->load());
}

TEST_F(SourceInitializationReuse, SourceTargetSlotsAndCSRConversionsInvalidate) {
  installNode();
  installEdge();
  for (const auto* ddl : {"ALTER TABLE R ADD p INT64 DEFAULT 5",
                          "ALTER TABLE R ADD q INT64 DEFAULT 7",
                          "ALTER TABLE R DROP p",
                          "ALTER TABLE W DROP spare",
                          "ALTER TABLE A DROP spare"}) {
    SCOPED_TRACE(ddl);
    const auto previous = maintainer("A");
    registry().ResetMaintenanceTiming();
    execute(ddl);
    EXPECT_NE(maintainer("A").get(),previous.get());
    EXPECT_EQ(timing("A").source_initialization_reuses,0);
    EXPECT_GT(timing("A").source_full_refreshes,0);
    checkNode();
    checkEdge();
  }
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE K DROP tag");
  EXPECT_EQ(timing("K").source_initialization_reuses,0);
  EXPECT_GT(timing("K").source_full_refreshes,0);
  execute("MATCH(w:W {id:1}) SET w.amount=-2");
  checkNode(-1);
  checkEdge(-1);
  amount(1,6,false);
  checkNode(-1);
  checkEdge(-1);
  amount(1,6,true);
  checkNode(5);
  checkEdge(5);
  reopen();
  checkNode(5);
  checkEdge(5);
}

TEST_F(SourceInitializationReuse, NewNodeAndUnrelatedFillRemainConservative) {
  installNode();
  registry().ResetMaintenanceTiming();
  execute("CREATE NODE TABLE Later(id INT64 PRIMARY KEY)");
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  checkNode();
  registry().ResetMaintenanceTiming();
  execute("FILL Unrelated(value,present) FROM (MATCH(u:Unrelated) "
          "WITH u,MIN(u.id) AS n RETURN u.id,n+1,true)");
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  checkNode();
  EXPECT_EQ(rows("MATCH(u:Unrelated) RETURN u.id,u.value,u.present"),(Rows{{1,2,1}}));
}

TEST_F(SourceInitializationReuse, SameNameDropRefillAndConflictingDefinitionKeepLifecycle) {
  installNode();
  const auto original = index("A");
  execute("CALL drop_index('A','" + original.name + "') RETURN *");
  EXPECT_FALSE(registry().IsIndexRegistered(original.name));
  execute("MATCH(a:A) SET a.value=777,a.present=true");
  execute("MATCH(w:W {id:1}) SET w.amount=-2");
  registry().ResetMaintenanceTiming();
  installNode();
  EXPECT_EQ(index("A").name,original.name);
  EXPECT_NE(index("A").ready.get(),original.ready.get());
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  checkNode(-1);
  // Canonical recomputed properties have one owner. A second generation
  // requires DROP; cache reuse must not weaken the existing ownership guard.
  const auto replacement = index("A");
  const auto refused = connection->Query("FILL A(value,present) FROM (" + nodeSource + ")");
  ASSERT_FALSE(refused);
  EXPECT_NE(refused.error().ToString().find("already owns"),std::string::npos);
  EXPECT_EQ(index("A").name,replacement.name);
  EXPECT_TRUE(registry().IsIndexRegistered(replacement.name));
  checkNode(-1);
}

TEST_F(SourceInitializationReuse, BuildingEntryAndExplicitRebuildDoNotReuse) {
  installNode();
  const auto original = index("A");
  // Use the same catalog lifecycle transition used before a FILL starts.
  // A clean old instance must not bypass the new BUILDING filter.
  catalog()->markExtendedIndexBuilding(original.name);
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE Unrelated ADD while_building INT64 DEFAULT 0");
  EXPECT_FALSE(registry().IsIndexRegistered(original.name));
  // Metadata restoration drops interrupted BUILDING definitions, just as
  // reopen does; an old clean instance must not resurrect the dropped entry.
  EXPECT_FALSE(catalog()->isExtendedIndexBuilding(original.name));
  EXPECT_FALSE(catalog()->containsExtendedIndex(
      catalogTransaction(), original.name));
  EXPECT_EQ(registry().GetMaintenanceTiming().source_initialization_reuses,0);
  // A fresh successful materialization has no old certificate to reuse.
  installNode();
  checkNode();
  EXPECT_GT(timing("A").source_full_refreshes,0);
  registry().ResetMaintenanceTiming();
  db->RefreshFillRegistry();
  checkNode();
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
}

TEST_F(SourceInitializationReuse, DirtyAndFailedAPRepairCannotExportCleanState) {
  installNode();
  installEdge();
  registry().InvalidateSourceQueries();
  registry().ResetMaintenanceTiming();
  // QueryProcessor repairs dirty sources before entering the schema barrier.
  // A subsequent clean transfer is legal, but it cannot skip this repair.
  execute("ALTER TABLE Unrelated ADD after_dirty INT64 DEFAULT 0");
  EXPECT_GT(timing("A").source_full_refreshes,0);
  EXPECT_GT(timing("K").source_full_refreshes,0);
  checkNode();
  checkEdge();
  setenv("NEUG_TEST_FAIL_SOURCE_REFRESH","1",1);
  std::string error;
  try {
    const auto failed = connection->Query("MATCH(w:W {id:1}) SET w.amount=-2");
    if (!failed) {
      error = failed.error().ToString();
    }
  } catch (const std::exception& failure) {
    error = failure.what();
  }
  unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
  ASSERT_NE(error.find("Injected source refresh failure"),std::string::npos)
      << "Injected repair must fail after attempting derived writes: " << error;
  EXPECT_FALSE(index("A").ready->load());
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE Unrelated ADD after_failed_repair INT64 DEFAULT 0");
  EXPECT_GT(timing("A").source_full_refreshes,0);
  EXPECT_GT(timing("K").source_full_refreshes,0);
  checkNode();
  checkEdge();
  EXPECT_EQ(rows("MATCH(w:W) RETURN w.id,w.amount ORDER BY w.id"),(Rows{{1,2},{2,4},{3,8}}));
}

TEST_F(SourceInitializationReuse, AbortReopenAndFirstDeleteRestoreDeclaredDefaults) {
  installNode();
  installEdge();
  execute("ALTER TABLE Unrelated ADD before_writes INT64 DEFAULT 0");
  amount(1,-2,false);
  EXPECT_FALSE(index("A").ready->load());
  registry().ResetMaintenanceTiming();
  checkNode();
  checkEdge();
  EXPECT_GT(timing("A").source_full_refreshes,0);
  amount(1,-2,true);
  checkNode(-1);
  checkEdge(-1);
  reopen();
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  // No query has executed since Open: the very first operation deletes the
  // last group, so cached subscriptions, DEFAULTs and private state all matter.
  execute("MATCH(a:A {id:1})-[r:R]->() DELETE r");
  checkNode(0,false);
  checkEdge(0,false);
  membership(1,1,true,false);
  checkNode(0,false);
  checkEdge(0,false);
  membership(1,1,true,true);
  checkNode(-1);
  checkEdge(-1);
  membership(1,1,false,false);
  checkNode(-1);
  checkEdge(-1);
  membership(1,1,false,true);
  checkNode(0,false);
  checkEdge(0,false);
  reopen();
  execute("MATCH(a:A {id:2})-[r:R]->() DELETE r");
  checkNode(0,false,0,false);
  checkEdge(0,false,0,false);
}

TEST_F(SourceInitializationReuse, MultipleTypedSourceDomainsAndTPDDLRemainConservative) {
  // Add an existing label as a new typed branch through the TP schema API.
  // This is outside the pure-QP-DDL proof boundary even though R is unchanged.
  installNode();
  transaction([&](auto& txn) {
    require(txn.CreateEdgeType("A","W2","R",{},true,
                              neug::EdgeStrategy::kMultiple,
                              neug::EdgeStrategy::kMultiple).ok(),
            "Cannot create additional typed R table");
  },true);
  // The old initialization signature was captured before this additional
  // typed R branch existed. A following pure DDL must detect that change.
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE Unrelated ADD after_typed_branch INT64 DEFAULT 0");
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  checkNode();
  execute("MATCH(a:A {id:1}),(w:W2 {id:1}) CREATE(a)-[:R]->(w)");
  const auto old = index("A");
  execute("CALL drop_index('A','" + old.name + "') RETURN *");
  installNode("MATCH(a:A)-[:R]->(w:W:W2) WITH a,MIN(w.amount) AS n "
              "RETURN a.id,n+1,true");
  checkNode(-2);
  registry().ResetMaintenanceTiming();
  execute("ALTER TABLE W2 ADD typed_guard INT64 DEFAULT 0");
  // W2 is a real member of the source union, not an unrelated table.
  EXPECT_EQ(timing("A").source_initialization_reuses,0);
  EXPECT_GT(timing("A").source_full_refreshes,0);
  checkNode(-2);
  execute("MATCH(a:A)-[r:R]->(w:W2) DELETE r");
  checkNode();
  amount(1,-2,true);
  checkNode(-1);
  reopen();
  checkNode(-1);
}
}  // namespace
