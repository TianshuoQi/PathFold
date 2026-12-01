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
// Computed BOOL is a stored value, not the presence of its source row.
#include <gtest/gtest.h>

#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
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
  if (!condition) throw std::runtime_error(message);
}

class RelationshipBooleanTransactions : public ::testing::Test {
 protected:
  using Rows = std::vector<std::vector<int64_t>>;
  static constexpr const char* body = "MATCH(a:Person)-[e:R]->(b:Target) ";

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open computed-Boolean fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* old = std::getenv("NEUG_DISABLE_INDEX_REWRITE"))
      previousRewrite = old;
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-relationship-boolean-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create Boolean fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    execute("CREATE NODE TABLE Person(id INT64 PRIMARY KEY)");
    execute("CREATE NODE TABLE Target(id INT64 PRIMARY KEY)");
    execute("CREATE NODE TABLE Witness(id INT64 PRIMARY KEY,code STRING)");
    execute("CREATE REL TABLE R(FROM Person TO Target,tag INT64,score INT64)");
    execute("CREATE REL TABLE S(FROM Person TO Witness)");
    // Equal scalar primary keys belong to different typed endpoint domains.
    execute("CREATE(:Person {id:1}),(:Person {id:2}),(:Target {id:1}),(:Target {id:2}),(:Witness {id:1,code:'yes'})");
    addAP(1, 1, 10, 1);
    addAP(1, 1, 11, -1);
    addAP(2, 1, 20, -1);
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (previousRewrite) setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewrite->c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void execute(const std::string& text) {
    const auto result = connection->Query(text);
    require(static_cast<bool>(result), text + (result ? "" : "\n" + result.error().ToString()));
  }
  Rows rows(const std::string& text) {
    const auto result = connection->Query(text, "read");
    require(static_cast<bool>(result), text + (result ? "" : "\n" + result.error().ToString()));
    Rows output;
    const auto& response = result->response();
    for (int row = 0; row < response.row_count(); ++row) {
      std::vector<int64_t> values;
      for (const auto& column : response.arrays()) {
        require(column.has_int64_array() || column.has_bool_array(), "Expected INT64/BOOL");
        values.push_back(column.has_int64_array() ? column.int64_array().values(row)
                                                : column.bool_array().values(row));
      }
      output.push_back(std::move(values));
    }
    std::sort(output.begin(), output.end());
    return output;
  }
  std::string inspect(const std::string& table, const std::string& originalSource,
                      bool duplicateKeys = false) {
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db->GetPlanner().get());
    require(planner != nullptr, "Fixture requires GOpt metadata");
    for (const auto* entry : planner->getMetadataManager()->getCatalog()->getExtendedIndexEntries(
             planner->getClientContext()->getTransaction())) {
      const auto& aux = entry->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
      if (aux.getTableName() != table) continue;
      EXPECT_TRUE(entry->isLoaded());
      EXPECT_TRUE(db->getFillIndexRegistry().IsIndexRegistered(entry->getName()));
      EXPECT_TRUE(aux.requiresSourceRecompute());
      EXPECT_FALSE(aux.usesWorkloadCompatibility());
      EXPECT_EQ(aux.getSourceQuery(), originalSource);
      if (duplicateKeys) {
        EXPECT_FALSE(aux.isRewriteReady());
      }
      const auto state = aux.getRowCountColumn();
      EXPECT_FALSE(state.empty());
      EXPECT_EQ(aux.getTargetColumns(), (std::vector<std::string>{"value", state}));
      return state;
    }
    throw std::runtime_error("Missing actual READY FILL " + table);
  }
  std::vector<int64_t> states(const std::string& table, const std::string& state) {
    const auto left = db->schema().get_vertex_label_id("Person");
    const auto right = db->schema().get_vertex_label_id("Target");
    const auto relation = db->schema().get_edge_label_id(table);
    const auto schema = db->schema().get_edge_schema(left, right, relation);
    EXPECT_EQ(schema->properties.at(schema->get_property_index(state)).id(), neug::DataTypeId::kInt64);
    const auto accessor = db->graph().GetEdgeDataAccessor(left, right, relation, state);
    const auto view = db->graph().GetGenericOutgoingGraphView(left, right, relation, neug::MAX_TIMESTAMP);
    std::vector<int64_t> output;
    db->graph().GetVertexSet(left, neug::MAX_TIMESTAMP).foreach_vertex([&](neug::vid_t src) {
      for (auto it = view.get_edges(src).begin(); it != view.get_edges(src).end(); ++it)
        output.push_back(accessor.get_data(it).as_int64());
    });
    std::sort(output.begin(), output.end());
    return output;
  }
  void install(const std::string& text) {
    source = text;
    execute("CREATE REL TABLE Computed(FROM Person TO Target,value BOOL DEFAULT true)");
    execute("FILL Computed() FROM (" + source + ")");
    rowCount = inspect("Computed", source);
  }
  void check(Rows expected) {
    std::sort(expected.begin(), expected.end());
    EXPECT_EQ(rows(source), expected);
    EXPECT_EQ(rows("MATCH(a:Person)-[r:Computed]->(b:Target) RETURN a.id,b.id,r.value"), expected);
    // A false value still owns a row, so every derived physical edge has 1.
    EXPECT_EQ(states("Computed", rowCount), std::vector<int64_t>(expected.size(), 1));
  }
  void addAP(int64_t src, int64_t dst, int64_t tag, int64_t score) {
    execute("MATCH(a:Person),(b:Target) WHERE a.id=" + std::to_string(src) +
            " AND b.id=" + std::to_string(dst) + " CREATE(a)-[:R {tag:" +
            std::to_string(tag) + ",score:" + std::to_string(score) + "}]->(b)");
  }
  void eraseAP(int64_t tag) {
    execute("MATCH(a:Person)-[e:R]->(b:Target) WHERE e.tag=" + std::to_string(tag) + " DELETE e");
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    open();
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& change, bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      change(txn);
      if (commit) require(txn.Commit(), "Computed-Boolean commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void changeTP(int64_t tag, std::optional<int64_t> score, bool commit) {
    transaction([&](auto& txn) {
      const auto left = txn.schema().get_vertex_label_id("Person");
      const auto right = txn.schema().get_vertex_label_id("Target");
      const auto relation = txn.schema().get_edge_label_id("R");
      const auto schema = txn.schema().get_edge_schema(left, right, relation);
      const auto tags = txn.GetEdgeDataAccessor(left, right, relation, schema->get_property_index("tag"));
      const auto view = txn.GetGenericOutgoingGraphView(left, right, relation);
      neug::vid_t src;
      require(txn.GetVertexIndex(left, neug::Property::from_int64(1), src), "Missing Person");
      for (auto it = view.get_edges(src).begin(); it != view.get_edges(src).end(); ++it) {
        if (tags.get_data(it).as_int64() != tag) continue;
        require(score ? txn.UpdateEdgeProperty(left, src, right, it.get_vertex(), relation,
                            it.get_offset(), -1, schema->get_property_index("score"),
                            neug::Property::from_int64(*score))
                      : txn.DeleteEdge(left, src, right, it.get_vertex(), relation, it.get_offset(), -1),
                "Witness change failed");
        return;
      }
      throw std::runtime_error("Missing witness tag");
    }, commit);
  }
  void addTP(int64_t tag, int64_t score, bool commit) {
    transaction([&](auto& txn) {
      const auto left = txn.schema().get_vertex_label_id("Person");
      const auto right = txn.schema().get_vertex_label_id("Target");
      const auto relation = txn.schema().get_edge_label_id("R");
      const auto schema = txn.schema().get_edge_schema(left, right, relation);
      auto values = txn.schema().get_edge_default_property_values(left, right, relation);
      values.at(schema->get_property_index("tag")) = neug::Property::from_int64(tag);
      values.at(schema->get_property_index("score")) = neug::Property::from_int64(score);
      neug::vid_t src, dst;
      require(txn.GetVertexIndex(left, neug::Property::from_int64(1), src), "Missing Person");
      require(txn.GetVertexIndex(right, neug::Property::from_int64(1), dst), "Missing Target");
      require(txn.AddEdge(left, src, right, dst, relation, values), "Witness insertion failed");
    }, commit);
  }

  std::string directory, source, rowCount;
  std::optional<std::string> previousRewrite;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(RelationshipBooleanTransactions, FalseValuesAndParallelWitnessBagSurviveAPAndReopen) {
  install(std::string(body) + "RETURN a.id,b.id,e.score>0");
  check({{1, 1, 1}, {1, 1, 0}, {2, 1, 0}});
  inspect("Computed", source, true);  // Duplicate endpoints do not become unique.
  execute("MATCH(a:Person)-[e:R]->(b:Target) WHERE e.tag=10 SET e.score=-2");
  check({{1, 1, 0}, {1, 1, 0}, {2, 1, 0}});
  eraseAP(10);
  check({{1, 1, 0}, {2, 1, 0}});
  eraseAP(11);
  check({{2, 1, 0}});
  reopen();
  check({{2, 1, 0}});
  addAP(1, 1, 12, 0);
  addAP(1, 2, 13, 4);
  check({{1, 1, 0}, {1, 2, 1}, {2, 1, 0}});
  reopen();
  check({{1, 1, 0}, {1, 2, 1}, {2, 1, 0}});
}

TEST_F(RelationshipBooleanTransactions, TPPropertyDeleteInsertAbortCommitRetainFalseRows) {
  install(std::string(body) + "RETURN a.id,b.id,e.score>0");
  changeTP(10, -3, false);
  check({{1, 1, 1}, {1, 1, 0}, {2, 1, 0}});
  changeTP(10, -3, true);
  check({{1, 1, 0}, {1, 1, 0}, {2, 1, 0}});
  changeTP(10, std::nullopt, false);
  check({{1, 1, 0}, {1, 1, 0}, {2, 1, 0}});
  changeTP(10, std::nullopt, true);
  changeTP(11, std::nullopt, false);
  check({{1, 1, 0}, {2, 1, 0}});
  changeTP(11, std::nullopt, true);
  check({{2, 1, 0}});
  addTP(12, -1, false);
  check({{2, 1, 0}});
  addTP(12, -1, true);
  check({{1, 1, 0}, {2, 1, 0}});
  reopen();
  check({{1, 1, 0}, {2, 1, 0}});
}

TEST_F(RelationshipBooleanTransactions, CaseAndBooleanConnectivesKeepOriginalAliasAndBag) {
  install(std::string(body) +
          "WITH a,b,CASE WHEN e.score>0 THEN (a.id=b.id) ELSE false END AS v "
          "RETURN a.id,b.id,NOT (NOT v) AND (a.id<=b.id)");
  check({{1, 1, 1}, {1, 1, 0}, {2, 1, 0}});
  execute("MATCH(a:Person)-[e:R]->(b:Target) WHERE e.tag=11 SET e.score=3");
  check({{1, 1, 1}, {1, 1, 1}, {2, 1, 0}});
  reopen();
  check({{1, 1, 1}, {1, 1, 1}, {2, 1, 0}});
}

TEST_F(RelationshipBooleanTransactions, AggregateBooleanIsValueAndNotWitnessCount) {
  install(std::string(body) + "WITH a,b,COUNT(*) AS n RETURN a.id,b.id,n>1");
  check({{1, 1, 1}, {2, 1, 0}});
  eraseAP(10);
  check({{1, 1, 0}, {2, 1, 0}});
  eraseAP(11);
  check({{2, 1, 0}});
  reopen();
  check({{2, 1, 0}});
}

TEST_F(RelationshipBooleanTransactions, NullableValueIsRejectedButNullTestIsARealBoolean) {
  execute("CREATE REL TABLE NullableValue(FROM Person TO Target,value BOOL)");
  for (const auto& text : {
      std::string(body) + "RETURN a.id,b.id,CASE WHEN e.score>0 THEN true ELSE CAST(NULL,'BOOL') END",
      std::string(body) + "OPTIONAL MATCH(a)-[:S]->(w:Witness) RETURN a.id,b.id,w.code='yes'"}) {
    const auto result = connection->Query("FILL NullableValue() FROM (" + text + ")");
    EXPECT_FALSE(result);
    if (!result) {
      EXPECT_NE(result.error().ToString().find("provably non-NULL"), std::string::npos);
    }
  }
  EXPECT_TRUE(rows("MATCH(a:Person)-[e:NullableValue]->(b:Target) RETURN a.id,b.id,e.value").empty());
  install(std::string(body) +
          "OPTIONAL MATCH(a)-[:S]->(w:Witness) RETURN a.id,b.id,w.code IS NULL");
  check({{1, 1, 1}, {1, 1, 1}, {2, 1, 1}});
  execute("MATCH(a:Person {id:1}),(w:Witness {id:1}) CREATE(a)-[:S]->(w)");
  check({{1, 1, 0}, {1, 1, 0}, {2, 1, 1}});
  execute("MATCH(a:Person)-[s:S]->(w:Witness) DELETE s");
  check({{1, 1, 1}, {1, 1, 1}, {2, 1, 1}});
  reopen();
  check({{1, 1, 1}, {1, 1, 1}, {2, 1, 1}});
}

TEST_F(RelationshipBooleanTransactions, ExistingCarrierFalseValueAndAbsentDefaultHaveDifferentState) {
  execute("CREATE REL TABLE K(FROM Person TO Target,tag INT64,value BOOL DEFAULT true)");
  execute("MATCH(a:Person {id:1}),(b:Target {id:1}) CREATE(a)-[:K {tag:1}]->(b)");
  execute("MATCH(a:Person {id:2}),(b:Target {id:2}) CREATE(a)-[:K {tag:0}]->(b)");
  const std::string text = "MATCH(a:Person)-[k:K]->(b:Target) WHERE k.tag>0 RETURN a.id,b.id,a.id<>b.id";
  execute("FILL K(value) FROM (" + text + ")");
  const auto state = inspect("K", text);
  EXPECT_EQ(rows("MATCH(a:Person)-[k:K]->(b:Target) RETURN a.id,b.id,k.value"), (Rows{{1, 1, 0}, {2, 2, 1}}));
  EXPECT_EQ(states("K", state), (std::vector<int64_t>{0, 1}));
  execute("MATCH(a:Person {id:1})-[k:K]->(b:Target) SET k.tag=0");
  EXPECT_EQ(rows("MATCH(a:Person)-[k:K]->(b:Target) RETURN a.id,b.id,k.value"), (Rows{{1, 1, 1}, {2, 2, 1}}));
  EXPECT_EQ(states("K", state), (std::vector<int64_t>{0, 0}));
  execute("MATCH(a:Person {id:1})-[k:K]->(b:Target) SET k.tag=1");
  reopen();
  EXPECT_EQ(rows("MATCH(a:Person)-[k:K]->(b:Target) RETURN a.id,b.id,k.value"), (Rows{{1, 1, 0}, {2, 2, 1}}));
  EXPECT_EQ(states("K", state), (std::vector<int64_t>{0, 1}));
}
}  // namespace
