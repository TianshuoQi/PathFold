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
// Native generated MAX(COUNT) views retain the complete source definition.
#include <gtest/gtest.h>
#include <cstdlib>
#include <filesystem>
#include <memory>
#include <optional>
#include <string>

#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

namespace {
class GroupedCountMaxTransactions : public ::testing::Test {
 protected:
  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    ASSERT_TRUE(db->Open(config));
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* previous = std::getenv("NEUG_DISABLE_INDEX_REWRITE"))
      previousRewriteSetting = previous;
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto base = std::getenv("TMPDIR");
    std::string pattern = std::string(base ? base : "/tmp") + "/neug-grouped-max-XXXXXX";
    ASSERT_NE(mkdtemp(pattern.data()), nullptr);
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* command : {
             "CREATE NODE TABLE Carrier(id INT64 PRIMARY KEY, value INT64 DEFAULT 0, present BOOL DEFAULT false)",
             "CREATE NODE TABLE Witness(id INT64 PRIMARY KEY)",
             "CREATE NODE TABLE Subgroup(id INT64 PRIMARY KEY)",
             "CREATE REL TABLE MEMBER(FROM Carrier TO Witness)",
             "CREATE REL TABLE BELONGS(FROM Witness TO Subgroup)",
             "CREATE (:Carrier {id:1}),(:Carrier {id:2}),(:Carrier {id:3})",
             "CREATE (:Witness {id:1}),(:Witness {id:2}),(:Witness {id:3}),(:Witness {id:4}),(:Witness {id:5}),(:Witness {id:6})",
             "CREATE (:Subgroup {id:1}),(:Subgroup {id:2})",
             "MATCH(w:Witness),(g:Subgroup) WHERE (w.id<=3 AND g.id=1) OR (w.id>3 AND g.id=2) CREATE(w)-[:BELONGS]->(g)",
             "MATCH(c:Carrier {id:1}),(w:Witness) WHERE w.id<=5 CREATE(c)-[:MEMBER]->(w)",
             "MATCH(c:Carrier {id:2}),(w:Witness {id:6}) CREATE(c)-[:MEMBER]->(w)",
             // The duplicate carrier alias and public true suffix match the
             // generated BI4 native interface, including a final PK group.
             "FILL Carrier(value,present) FROM (MATCH(c:Carrier)-[:MEMBER]->(w:Witness)-[:BELONGS]->(g:Subgroup) "
             "WITH g AS subgroup,c AS carrier,count(w) AS n,c AS retained "
             "RETURN retained.id,MAX(n),true)"}) {
      execute(command);
      if (HasFatalFailure()) return;
    }
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (previousRewriteSetting)
      setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewriteSetting->c_str(), 1);
    else
      unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void execute(const std::string& query) {
    const auto result = connection->Query(query);
    ASSERT_TRUE(result) << (result ? "" : result.error().ToString()) << '\n' << query;
  }
  void check(int64_t first, bool firstPresent = true) {
    const auto original = connection->Query(
        "MATCH(c:Carrier)-[:MEMBER]->(w:Witness)-[:BELONGS]->(g:Subgroup) "
        "WITH c,g,count(w) AS n RETURN c.id,MAX(n) ORDER BY c.id", "read");
    const auto indexed = connection->Query(
        "MATCH(c:Carrier) WHERE c.present=true RETURN c.id,c.value ORDER BY c.id", "read");
    ASSERT_TRUE(original) << (original ? "" : original.error().ToString());
    ASSERT_TRUE(indexed) << (indexed ? "" : indexed.error().ToString());
    const auto& left = original.value().response();
    const auto& right = indexed.value().response();
    ASSERT_EQ(left.row_count(), right.row_count());
    for (size_t row = 0; row < left.row_count(); ++row)
      for (size_t column = 0; column < 2; ++column)
        EXPECT_EQ(left.arrays(column).int64_array().values(row),
                  right.arrays(column).int64_array().values(row));
    const auto all = connection->Query(
        "MATCH(c:Carrier) RETURN c.id,c.value,c.present ORDER BY c.id", "read");
    ASSERT_TRUE(all);
    const auto& rows = all.value().response();
    ASSERT_EQ(rows.row_count(), 3);
    EXPECT_EQ(rows.arrays(1).int64_array().values(0), first);
    EXPECT_EQ(rows.arrays(2).bool_array().values(0), firstPresent);
    EXPECT_EQ(rows.arrays(1).int64_array().values(1), 1);
    EXPECT_TRUE(rows.arrays(2).bool_array().values(1));
    EXPECT_EQ(rows.arrays(1).int64_array().values(2), 0);
    EXPECT_FALSE(rows.arrays(2).bool_array().values(2));
  }
  void deleteInTransaction(int64_t witness, bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto transaction = session->GetUpdateTransaction();
      const auto carrier = transaction.schema().get_vertex_label_id("Carrier");
      const auto member = transaction.schema().get_vertex_label_id("Witness");
      neug::vid_t source, destination;
      ASSERT_TRUE(transaction.GetVertexIndex(carrier, neug::Property::from_int64(1), source));
      ASSERT_TRUE(transaction.GetVertexIndex(member, neug::Property::from_int64(witness), destination));
      ASSERT_TRUE(transaction.DeleteEdges(carrier, source, member, destination,
                                         transaction.schema().get_edge_label_id("MEMBER")));
      if (commit) {
        EXPECT_TRUE(transaction.Commit());
      } else {
        transaction.Abort();
      }
    }
    connection = db->Connect();
  }
  std::string directory;
  std::optional<std::string> previousRewriteSetting;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(GroupedCountMaxTransactions, WinningGroupDeletionAbsenceAbortAndReopen) {
  check(3);
  deleteInTransaction(1, false);
  check(3);
  deleteInTransaction(1, true);
  check(2);
  // Removing the former winner must reveal a different subgroup's maximum.
  execute("MATCH(c:Carrier {id:1})-[e:MEMBER]->(w:Witness) WHERE w.id<=3 DELETE e");
  check(2);
  execute("MATCH(c:Carrier {id:1}),(w:Witness {id:6}) CREATE(c)-[:MEMBER]->(w)");
  check(3);
  connection.reset();
  db->CreateFinalCheckpoint();
  db->Close();
  open();
  check(3);
  deleteInTransaction(4, true);
  check(2);
  execute("MATCH(c:Carrier {id:1})-[e:MEMBER]->() DELETE e");
  check(0, false);
  execute("MATCH(c:Carrier {id:1}),(w:Witness {id:1}) CREATE(c)-[:MEMBER]->(w)");
  check(1);
}
}  // namespace
