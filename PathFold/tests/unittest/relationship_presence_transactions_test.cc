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
// A REL FILL with endpoint keys and TRUE must have an executable maintainer.
// DISTINCT keeps parallel witnesses separate from the existing carrier bag.
#include <gtest/gtest.h>

#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <functional>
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
  if (!condition) throw std::runtime_error(message);
}

class RelationshipPresenceTransactions : public ::testing::Test {
 protected:
  using Rows = std::vector<std::vector<int64_t>>;
  static constexpr const char* inside = "2011-02-25 00:00:00";
  static constexpr const char* outside = "2012-01-01 00:00:00";

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open relationship-presence fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* previous = std::getenv("NEUG_DISABLE_INDEX_REWRITE"))
      previousRewrite = previous;
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-relationship-presence-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create presence fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    execute("CREATE NODE TABLE Person(id INT64 PRIMARY KEY)");
    execute("CREATE REL TABLE K(FROM Person TO Person,created TIMESTAMP,tag INT64,present BOOL DEFAULT false)");
    execute("CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3})");
    addAP(1, 2, 10, inside);
    addAP(1, 2, 11, inside);
    addAP(1, 2, 12, outside);
    addAP(2, 1, 20, outside);
    addAP(2, 3, 30, outside);
    source = "MATCH(a:Person)-[e:K]-(b:Person) "
             "MATCH(a)-[:K]->(b) "
             "WHERE e.created<=CAST('2011-02-28 02:47:31','TIMESTAMP') "
             "AND CAST('2011-02-21 02:47:31','TIMESTAMP')<=e.created "
             "RETURN DISTINCT a.id,b.id,true";
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (previousRewrite) setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewrite->c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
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
    Rows output;
    const auto& response = result->response();
    for (int row = 0; row < response.row_count(); ++row) {
      std::vector<int64_t> values;
      for (const auto& column : response.arrays()) {
        require(column.has_int64_array() || column.has_bool_array(), "Expected INT64 or BOOL");
        values.push_back(column.has_int64_array() ? column.int64_array().values(row)
                                                : column.bool_array().values(row));
      }
      output.push_back(std::move(values));
    }
    return output;
  }
  void install() {
    execute("FILL K(present) FROM (" + source + ")");
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db->GetPlanner().get());
    require(planner != nullptr, "Fixture requires GOpt metadata");
    const auto entries = planner->getMetadataManager()->getCatalog()->getExtendedIndexEntries(
        planner->getClientContext()->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& aux = entries[0]->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
    EXPECT_TRUE(entries[0]->isLoaded());
    EXPECT_TRUE(db->getFillIndexRegistry().IsIndexRegistered(entries[0]->getName()));
    EXPECT_TRUE(aux.requiresSourceRecompute());
    EXPECT_FALSE(aux.usesWorkloadCompatibility());
    EXPECT_EQ(aux.getSourceQuery(), source);
    rowCount = aux.getRowCountColumn();
    ASSERT_FALSE(rowCount.empty());
    EXPECT_EQ(aux.getTargetColumns(), (std::vector<std::string>{"present", rowCount}));
    const auto person = db->schema().get_vertex_label_id("Person");
    const auto relation = db->schema().get_edge_label_id("K");
    const auto edge = db->schema().get_edge_schema(person, person, relation);
    EXPECT_EQ(edge->properties.at(edge->get_property_index(rowCount)).id(),
              neug::DataTypeId::kInt64);
  }
  void check(const std::vector<std::pair<int64_t, bool>>& expected) {
    Rows wanted;
    for (const auto& [tag, present] : expected)
      wanted.push_back({tag, present});
    EXPECT_EQ(rows("MATCH(a:Person)-[k:K]->(b:Person) RETURN k.tag,k.present ORDER BY k.tag"),
              wanted);
    // Reserved maintenance columns are intentionally inaccessible to public
    // Cypher. Check the native row count internally after the public read has
    // completed any required source refresh, retaining every physical carrier.
    const auto label = db->schema().get_vertex_label_id("Person");
    const auto relation = db->schema().get_edge_label_id("K");
    const auto tags = db->graph().GetEdgeDataAccessor(label, label, relation, "tag");
    const auto counts = db->graph().GetEdgeDataAccessor(label, label, relation, rowCount);
    const auto view = db->graph().GetGenericOutgoingGraphView(
        label, label, relation, neug::MAX_TIMESTAMP);
    Rows states;
    db->graph().GetVertexSet(label, neug::MAX_TIMESTAMP).foreach_vertex([&](neug::vid_t src) {
      for (auto it = view.get_edges(src).begin(); it != view.get_edges(src).end(); ++it)
        states.push_back({tags.get_data(it).as_int64(), counts.get_data(it).as_int64()});
    });
    std::sort(states.begin(), states.end());
    EXPECT_EQ(states, wanted);
    EXPECT_EQ(rows(source + " ORDER BY a.id,b.id"),
              rows("MATCH(a:Person)-[k:K]->(b:Person) WHERE k.present "
                   "RETURN DISTINCT a.id,b.id,true ORDER BY a.id,b.id"));
  }
  void addAP(int64_t src, int64_t dst, int64_t tag, const std::string& date) {
    execute("MATCH(a:Person),(b:Person) WHERE a.id=" + std::to_string(src) +
            " AND b.id=" + std::to_string(dst) + " CREATE(a)-[:K {tag:" +
            std::to_string(tag) + ",created:TIMESTAMP('" + date + "')}]->(b)");
  }
  void eraseAP(int64_t tag) {
    execute("MATCH(a:Person)-[k:K]->(b:Person) WHERE k.tag=" +
            std::to_string(tag) + " DELETE k");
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
      if (commit) require(txn.Commit(), "Relationship-presence commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void changeTP(int64_t tag, const std::optional<std::string>& date, bool commit) {
    transaction([&](auto& txn) {
      const auto label = txn.schema().get_vertex_label_id("Person");
      const auto relation = txn.schema().get_edge_label_id("K");
      const auto edge = txn.schema().get_edge_schema(label, label, relation);
      const auto tags = txn.GetEdgeDataAccessor(label, label, relation, edge->get_property_index("tag"));
      const auto view = txn.GetGenericOutgoingGraphView(label, label, relation);
      neug::vid_t src, dst;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(1), src), "Missing source");
      require(txn.GetVertexIndex(label, neug::Property::from_int64(2), dst), "Missing destination");
      for (auto it = view.get_edges(src).begin(); it != view.get_edges(src).end(); ++it) {
        if (it.get_vertex() != dst || tags.get_data(it).as_int64() != tag) continue;
        require(date ? txn.UpdateEdgeProperty(label, src, label, dst, relation,
                          it.get_offset(), -1, edge->get_property_index("created"),
                          neug::Property::from_datetime(neug::DateTime(*date)))
                     : txn.DeleteEdge(label, src, label, dst, relation, it.get_offset(), -1),
                "Physical witness change failed");
        return;
      }
      throw std::runtime_error("Missing witness tag");
    }, commit);
  }
  void addTP(int64_t tag, bool commit) {
    transaction([&](auto& txn) {
      const auto label = txn.schema().get_vertex_label_id("Person");
      const auto relation = txn.schema().get_edge_label_id("K");
      const auto edge = txn.schema().get_edge_schema(label, label, relation);
      auto values = txn.schema().get_edge_default_property_values(label, label, relation);
      values.at(edge->get_property_index("created")) = neug::Property::from_datetime(neug::DateTime(inside));
      values.at(edge->get_property_index("tag")) = neug::Property::from_int64(tag);
      neug::vid_t src, dst;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(1), src), "Missing source");
      require(txn.GetVertexIndex(label, neug::Property::from_int64(2), dst), "Missing destination");
      require(txn.AddEdge(label, src, label, dst, relation, values), "Witness insertion failed");
    }, commit);
  }

  std::string directory, source, rowCount;
  std::optional<std::string> previousRewrite;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(RelationshipPresenceTransactions, DistinctTemporalSourceMaintainsCarrierBagAcrossAPAndReopen) {
  install();
  check({{10, true}, {11, true}, {12, true}, {20, true}, {30, false}});
  eraseAP(10);
  check({{11, true}, {12, true}, {20, true}, {30, false}});
  execute("MATCH(a:Person)-[k:K]->(b:Person) WHERE k.tag=11 SET k.created=TIMESTAMP('2012-01-01 00:00:00')");
  check({{11, false}, {12, false}, {20, false}, {30, false}});
  addAP(2, 1, 21, inside);
  check({{11, true}, {12, true}, {20, true}, {21, true}, {30, false}});
  eraseAP(21);
  check({{11, false}, {12, false}, {20, false}, {30, false}});
  reopen();
  check({{11, false}, {12, false}, {20, false}, {30, false}});
  addAP(1, 2, 10, inside);
  addAP(1, 2, 13, outside);
  check({{10, true}, {11, true}, {12, true}, {13, true}, {20, true}, {30, false}});
}

TEST_F(RelationshipPresenceTransactions, TPAbortCommitLastWitnessAndReinsertPreservePresenceAndPrivateState) {
  install();
  changeTP(10, std::nullopt, false);
  check({{10, true}, {11, true}, {12, true}, {20, true}, {30, false}});
  changeTP(10, std::nullopt, true);
  check({{11, true}, {12, true}, {20, true}, {30, false}});
  changeTP(11, std::nullopt, false);
  check({{11, true}, {12, true}, {20, true}, {30, false}});
  changeTP(11, std::nullopt, true);
  check({{12, false}, {20, false}, {30, false}});
  addTP(40, false);
  check({{12, false}, {20, false}, {30, false}});
  addTP(40, true);
  check({{12, true}, {20, true}, {30, false}, {40, true}});
  reopen();
  check({{12, true}, {20, true}, {30, false}, {40, true}});
  changeTP(40, std::string(outside), false);
  check({{12, true}, {20, true}, {30, false}, {40, true}});
  changeTP(40, std::string(outside), true);
  check({{12, false}, {20, false}, {30, false}, {40, false}});
  reopen();
  check({{12, false}, {20, false}, {30, false}, {40, false}});
}

TEST_F(RelationshipPresenceTransactions, BooleanRouteDoesNotAdmitFalseNullOrOptionalOnlyKeys) {
  for (const auto* projection : {"false", "CAST(NULL,'BOOL')"}) {
    const auto result = connection->Query(
        "FILL K(present) FROM (MATCH(a:Person)-[:K]->(b:Person) "
        "RETURN DISTINCT a.id,b.id," + std::string(projection) + ")");
    EXPECT_FALSE(result) << projection;
  }
  const auto result = connection->Query(
      "FILL K(present) FROM (OPTIONAL MATCH(a:Person)-[:K]->(b:Person) "
      "RETURN DISTINCT a.id,b.id,true)");
  EXPECT_FALSE(result);
}

TEST_F(RelationshipPresenceTransactions, DerivedBooleanValueKeepsDistinctSourceAndPrivateState) {
  execute("CREATE REL TABLE Selected(FROM Person TO Person,present BOOL DEFAULT false)");
  const auto direct =
      "MATCH(a:Person)-[e:K]->(b:Person) "
      "WHERE e.created<CAST('2011-03-01','TIMESTAMP') "
      "WITH DISTINCT a,b,true AS p RETURN a.id,b.id,p";
  execute("FILL Selected() FROM (" + std::string(direct) + ")");
  EXPECT_EQ(rows("MATCH(a:Person)-[s:Selected]->(b:Person) RETURN a.id,b.id,s.present"),
            (Rows{{1, 2, 1}}));
  const auto label = db->schema().get_vertex_label_id("Person");
  const auto relation = db->schema().get_edge_label_id("Selected");
  const auto edge = db->schema().get_edge_schema(label, label, relation);
  ASSERT_EQ(edge->properties.size(), 2u);  // BOOL value and native INT64 state.
  EXPECT_EQ(edge->properties.back().id(), neug::DataTypeId::kInt64);
  eraseAP(10);
  EXPECT_EQ(rows("MATCH(a:Person)-[s:Selected]->(b:Person) RETURN a.id,b.id,s.present"),
            (Rows{{1, 2, 1}}));
  eraseAP(11);
  EXPECT_TRUE(rows("MATCH(a:Person)-[s:Selected]->(b:Person) RETURN a.id,b.id,s.present").empty());
  reopen();
  EXPECT_TRUE(rows("MATCH(a:Person)-[s:Selected]->(b:Person) RETURN a.id,b.id,s.present").empty());
}
}  // namespace
