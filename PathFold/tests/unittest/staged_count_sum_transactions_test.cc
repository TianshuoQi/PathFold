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
// Staged OPTIONAL aggregates are usable materializations with explicit source
// write protection until their ordered stages have an incremental maintainer.
#include <gtest/gtest.h>
#include <unistd.h>
#include <filesystem>
#include <functional>
#include <memory>
#include <string>

#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/insert_transaction.h"
#include "neug/transaction/update_transaction.h"

namespace {
class StagedCountSumTransactions : public ::testing::Test {
 protected:
  void SetUp() override {
    char temporary[] = "/tmp/neug-staged-count-sum-XXXXXX";
    ASSERT_NE(mkdtemp(temporary), nullptr);
    directory = temporary;
    db = std::make_unique<neug::NeugDB>();
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_after_recovery = false;
    ASSERT_TRUE(db->Open(config));
    connection = db->Connect();
    for (const auto* command : {
        "CREATE NODE TABLE Person(id INT64 PRIMARY KEY, unused INT64 DEFAULT 7, value INT64, present BOOL DEFAULT false)",
        "CREATE NODE TABLE Tag(id INT64 PRIMARY KEY, unused INT64 DEFAULT 0, score INT64)",
        "CREATE NODE TABLE Unrelated(id INT64 PRIMARY KEY, value INT64 DEFAULT 0)",
        "CREATE REL TABLE INTEREST(FROM Person TO Tag, weight INT64 DEFAULT 1, spare INT64 DEFAULT 0)",
        "CREATE REL TABLE KNOWS(FROM Person TO Person)",
        "CREATE (:Person {id:1}),(:Person {id:2}),(:Person {id:3})",
        "CREATE (:Tag {id:1,score:3}),(:Tag {id:2}),(:Tag {id:3})",
        "MATCH(p:Person {id:1}),(t:Tag) WHERE t.id<3 CREATE(p)-[:INTEREST]->(t)",
        "MATCH(p:Person {id:1}),(q:Person {id:2}) CREATE(p)-[:KNOWS]->(q),(p)-[:KNOWS]->(q)"}) {
      execute(command);
      if (HasFatalFailure()) return;
    }
    const auto baseline = connection->Query(original, "read");
    ASSERT_TRUE(baseline);
    ASSERT_EQ(baseline.value().response().row_count(), 1);
    ASSERT_TRUE(baseline.value().response().arrays(0).has_int64_array());
    baselineTotal = baseline.value().response().arrays(0).int64_array().values(0);
    execute("FILL Person(value,present) FROM (MATCH(p:Person) "
        "OPTIONAL MATCH(p)-[i:INTEREST]->(t:Tag) WHERE i.weight>0 "
        "WITH p,count(t.score) AS n OPTIONAL MATCH(p)-[:KNOWS]->(q:Person) "
        "WITH p,sum(n) AS value RETURN p.id,value,true)");
    if (HasFatalFailure()) return;
    db->RefreshFillRegistry();
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
  }
  void execute(const std::string& query) {
    const auto result = connection->Query(query);
    ASSERT_TRUE(result) << (result ? "" : result.error().ToString()) << '\n' << query;
  }
  void checkOriginal() {
    const auto result = connection->Query(original, "read");
    ASSERT_TRUE(result) << (result ? "" : result.error().ToString());
    ASSERT_EQ(result.value().response().row_count(), 1);
    ASSERT_TRUE(result.value().response().arrays(0).has_int64_array());
    EXPECT_EQ(result.value().response().arrays(0).int64_array().values(0), baselineTotal);
  }
  void expectBlocked(const std::function<void()>& mutation) {
    try {
      mutation();
      FAIL() << "Source mutation succeeded for an unmaintained staged FILL";
    } catch (const std::exception& error) {
      const std::string text = error.what();
      EXPECT_NE(text.find("Staged"), std::string::npos) << text;
      EXPECT_NE(text.find("DROP"), std::string::npos) << text;
    }
  }
  int property(const neug::Schema& schema, neug::label_t label, const std::string& name) {
    const auto names = schema.get_vertex_property_names(label);
    for (size_t i = 0; i < names.size(); ++i) if (names[i] == name) return i;
    throw std::runtime_error("Missing fixture property " + name);
  }
  std::string directory;
  const std::string original =
      "MATCH(p:Person) OPTIONAL MATCH(p)-[i:INTEREST]->(t:Tag) WHERE i.weight>0 "
      "WITH p,count(t.score) AS n OPTIONAL MATCH(p)-[:KNOWS]->(q:Person) RETURN sum(n) AS total";
  int64_t baselineTotal = 0;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(StagedCountSumTransactions, APRejectsOnlySourceDependenciesBeforeChangingValues) {
  for (const auto* mutation : {
      "CREATE (:Person {id:9})",
      "MATCH(p:Person {id:3}) DELETE p",
      "MATCH(t:Tag {id:3}) DELETE t",
      "MATCH(p:Person {id:1}),(t:Tag {id:3}) CREATE(p)-[:INTEREST]->(t)",
      "MATCH(p:Person)-[i:INTEREST]->(t:Tag) DELETE i",
      "MATCH(t:Tag {id:1}) SET t.score=9",
      "ALTER TABLE Tag DROP unused",
      "ALTER TABLE INTEREST DROP spare",
      "MATCH(p:Person)-[i:INTEREST]->(t:Tag) SET i.weight=0"}) {
    const auto result = connection->Query(mutation);
    ASSERT_FALSE(result) << mutation;
    const auto error = result.error().ToString();
    EXPECT_NE(error.find("Staged"), std::string::npos) << error;
    EXPECT_NE(error.find("DROP"), std::string::npos) << error;
    checkOriginal();
  }
  execute("CREATE (:Unrelated {id:1})");
  execute("MATCH(u:Unrelated) SET u.value=42");
  execute("MATCH(t:Tag) SET t.unused=9");
  execute("MATCH(p:Person) SET p.unused=9");
  execute("MATCH(p:Person)-[i:INTEREST]->(t:Tag) SET i.spare=9");
  checkOriginal();
}

TEST_F(StagedCountSumTransactions, TPUpdateAndInsertGuardBeforeStagingSourceWrites) {
  {
    auto service = std::make_shared<neug::NeugDBService>(*db);
    auto session = service->AcquireSession();
    {
      auto txn = session->GetUpdateTransaction();
      const auto p = txn.schema().get_vertex_label_id("Person");
      const auto t = txn.schema().get_vertex_label_id("Tag");
      const auto e = txn.schema().get_edge_label_id("INTEREST");
      neug::vid_t person, tag, isolated, created;
      ASSERT_TRUE(txn.GetVertexIndex(p, neug::Property::from_int64(1), person));
      ASSERT_TRUE(txn.GetVertexIndex(t, neug::Property::from_int64(1), tag));
      ASSERT_TRUE(txn.GetVertexIndex(p, neug::Property::from_int64(3), isolated));
      expectBlocked([&] { txn.AddVertex(p, neug::Property::from_int64(9), {}, created); });
      expectBlocked([&] { txn.DeleteVertex(p, isolated); });
      expectBlocked([&] { txn.AddEdge(p, person, t, tag, e,
          {neug::Property::from_int64(1), neug::Property::from_int64(0)}); });
      expectBlocked([&] { txn.DeleteEdges(p, person, t, tag, e); });
      const auto score = property(txn.schema(), t, "score");
      // Removing a preceding unused column would renumber the protected
      // property. Direct TP schema APIs cannot leave cached IDs stale.
      expectBlocked([&] { txn.DeleteVertexProperties("Tag", {"unused"}, true); });
      expectBlocked([&] { txn.DeleteEdgeProperties("Person", "Tag", "INTEREST", {"spare"}, true); });
      expectBlocked([&] { txn.RenameVertexProperties("Tag", {{"unused", "score"}}, true); });
      expectBlocked([&] { txn.RenameEdgeProperties("Person", "Tag", "INTEREST", {{"spare", "weight"}}, true); });
      expectBlocked([&] { txn.UpdateVertexProperty(t, tag, score, neug::Property::from_int64(9)); });
      EXPECT_EQ(txn.GetVertexProperty(t, tag, score).as_int64(), 3);
      EXPECT_FALSE(txn.GetVertexIndex(p, neug::Property::from_int64(9), created));
      EXPECT_TRUE(txn.UpdateVertexProperty(t, tag, property(txn.schema(), t, "unused"),
                                          neug::Property::from_int64(9)));
      const auto unrelated = txn.schema().get_vertex_label_id("Unrelated");
      EXPECT_TRUE(txn.AddVertex(unrelated, neug::Property::from_int64(1),
                               {neug::Property::from_int64(1)}, created));
      EXPECT_TRUE(txn.Commit());
    }
    {
      auto txn = session->GetInsertTransaction();
      const auto p = txn.schema().get_vertex_label_id("Person");
      const auto t = txn.schema().get_vertex_label_id("Tag");
      neug::vid_t person, tag, created;
      ASSERT_TRUE(txn.GetVertexIndex(p, neug::Property::from_int64(1), person));
      ASSERT_TRUE(txn.GetVertexIndex(t, neug::Property::from_int64(1), tag));
      expectBlocked([&] { txn.AddVertex(p, neug::Property::from_int64(9), {}, created); });
      expectBlocked([&] { txn.AddEdge(p, person, t, tag,
          txn.schema().get_edge_label_id("INTEREST"),
          {neug::Property::from_int64(1), neug::Property::from_int64(0)}); });
      txn.Abort();
    }
  }
  // Starting the TP service closes the prior AP connection.
  connection = db->Connect();
  checkOriginal();
}

TEST_F(StagedCountSumTransactions, ParallelIndexTasksCannotDisableSourceGuards) {
  for (const auto* query : {"CREATE (:Person {id:9})",
                            "MATCH(t:Tag {id:1}) SET t.score=9",
                            "ALTER TABLE Tag DROP unused"}) {
    neug::ParallelIndexTask task;
    task.name = "source-mutation";
    task.query = query;
    task.access_mode = "update";
    const auto result = connection->QueryParallelIndexTasks({task}, 1);
    ASSERT_FALSE(result) << query;
    EXPECT_NE(result.error().ToString().find("Staged"), std::string::npos)
        << result.error().ToString();
    checkOriginal();
  }
  neug::ParallelIndexTask unrelated;
  unrelated.name = "unrelated-mutation";
  unrelated.query = "CREATE (:Unrelated {id:1})";
  unrelated.access_mode = "update";
  const auto result = connection->QueryParallelIndexTasks({unrelated}, 1);
  ASSERT_TRUE(result) << (result ? "" : result.error().ToString());
  checkOriginal();
}

TEST_F(StagedCountSumTransactions, DroppingTheIndexReleasesAPAndTPSourceGuards) {
  auto indexes = connection->Query("CALL show_indexes() RETURN *", "read");
  ASSERT_TRUE(indexes);
  ASSERT_EQ(indexes.value().response().row_count(), 1);
  const auto name = indexes.value().response().arrays(1).string_array().values(0);
  execute("CALL drop_index('Person','" + name + "') RETURN *");
  execute("CREATE (:Person {id:9})");
  execute("MATCH(t:Tag {id:1}) SET t.score=9");
  {
    auto service = std::make_shared<neug::NeugDBService>(*db);
    auto session = service->AcquireSession();
    auto txn = session->GetUpdateTransaction();
    const auto p = txn.schema().get_vertex_label_id("Person");
    const auto t = txn.schema().get_vertex_label_id("Tag");
    neug::vid_t person, tag;
    ASSERT_TRUE(txn.GetVertexIndex(p, neug::Property::from_int64(9), person));
    ASSERT_TRUE(txn.GetVertexIndex(t, neug::Property::from_int64(1), tag));
    EXPECT_TRUE(txn.AddEdge(p, person, t, tag, txn.schema().get_edge_label_id("INTEREST"),
                           {neug::Property::from_int64(1), neug::Property::from_int64(0)}));
    EXPECT_TRUE(txn.UpdateVertexProperty(t, tag, property(txn.schema(), t, "score"),
                                        neug::Property::from_int64(10)));
    EXPECT_TRUE(txn.Commit());
  }
}

TEST_F(StagedCountSumTransactions, DerivedRelationshipDependenciesAreRejectedInBothOrders) {
  const std::string producer =
      "FILL KNOWS() FROM (MATCH(p:Person)-[:INTEREST]->(t:Tag)<-[:INTEREST]-(q:Person) "
      "RETURN p.id,q.id)";
  auto refused = connection->Query(producer);
  ASSERT_FALSE(refused);
  EXPECT_NE(refused.error().ToString().find("Staged"), std::string::npos)
      << refused.error().ToString();
  checkOriginal();
  auto indexes = connection->Query("CALL show_indexes() RETURN *", "read");
  ASSERT_TRUE(indexes);
  ASSERT_EQ(indexes.value().response().row_count(), 1);
  const auto name = indexes.value().response().arrays(1).string_array().values(0);
  execute("CALL drop_index('Person','" + name + "') RETURN *");
  // Derived relationship materializations now own their complete target.
  execute("MATCH ()-[k:KNOWS]->() DELETE k");
  execute(producer);
  ASSERT_FALSE(HasFatalFailure());
  auto refusedRebuild = connection->Query(
      "FILL Person(value,present) FROM (MATCH(p:Person) "
      "OPTIONAL MATCH(p)-[i:INTEREST]->(t:Tag) WHERE i.weight>0 "
      "WITH p,count(t.score) AS n OPTIONAL MATCH(p)-[:KNOWS]->(q:Person) "
      "WITH p,sum(n) AS value RETURN p.id,value,true)");
  ASSERT_FALSE(refusedRebuild);
  EXPECT_NE(refusedRebuild.error().ToString().find("Staged"), std::string::npos)
      << refusedRebuild.error().ToString();
}
}  // namespace
