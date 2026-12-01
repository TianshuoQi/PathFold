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
// Source-query FILL refresh restores declared defaults when a group disappears.
#include <gtest/gtest.h>

#include <cstdlib>
#include <filesystem>
#include <functional>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

class SourceDefaultTransactions : public ::testing::Test {
 protected:
  using Node = std::tuple<int64_t, double, std::string, bool>;
  using Edge = std::tuple<int64_t, int64_t, double, int64_t, bool>;
  static constexpr double absentEdge = 10000000000000.0;

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open source-default fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* value = std::getenv("NEUG_DISABLE_INDEX_REWRITE"))
      previousRewrite = value;
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-source-default-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create default fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* text : {
        "CREATE NODE TABLE Carrier(id INT64 PRIMARY KEY,value DOUBLE DEFAULT 37.5,note STRING DEFAULT 'absent',present BOOL DEFAULT false)",
        "CREATE NODE TABLE Target(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Witness(id INT64 PRIMARY KEY,amount DOUBLE)",
        "CREATE REL TABLE MEMBER(FROM Carrier TO Witness)",
        "CREATE REL TABLE DEST(FROM Witness TO Target)",
        "CREATE REL TABLE K(FROM Carrier TO Target,value DOUBLE DEFAULT 10000000000000.0,note INT64 DEFAULT 17,present BOOL DEFAULT false)",
        "CREATE(:Carrier {id:1}),(:Carrier {id:2}),(:Carrier {id:3}),(:Carrier {id:4})",
        "CREATE(:Target {id:1}),(:Target {id:2})",
        "CREATE(:Witness {id:1,amount:2.0}),(:Witness {id:2,amount:4.0}),(:Witness {id:3,amount:8.0})",
        "MATCH(c:Carrier),(w:Witness) WHERE (c.id=1 AND w.id<=2) OR (c.id=2 AND w.id=3) CREATE(c)-[:MEMBER]->(w)",
        "MATCH(w:Witness),(t:Target) WHERE (w.id<=2 AND t.id=1) OR (w.id=3 AND t.id=2) CREATE(w)-[:DEST]->(t)",
        "MATCH(c:Carrier),(t:Target) WHERE (c.id=1 AND t.id<=2) OR (c.id=2 AND t.id=2) OR (c.id=3 AND t.id=1) CREATE(c)-[:K]->(t)"})
      execute(text);
    // MIN plus scalar finalization and presence uses SOURCE_QUERY_RECOMPUTE.
    // Sparse source groups intentionally omit some existing carrier keys.
    nodeSource = "MATCH(c:Carrier)-[:MEMBER]->(w:Witness) "
                 "WITH c,MIN(w.amount) AS n RETURN c.id,n+0.25,"
                 "CASE WHEN n>0 THEN 'seen' ELSE 'low' END,true";
    edgeSource = "MATCH(c:Carrier)-[:K]->(t:Target),"
                 "(c)-[:MEMBER]->(w:Witness)-[:DEST]->(t) "
                 "WITH c,t,MIN(w.amount) AS n RETURN c.id,t.id,n+0.25,"
                 "CASE WHEN n>0 THEN 1 ELSE -1 END,true";
    execute("FILL Carrier(value,note,present) FROM (" + nodeSource + ")");
    execute("FILL K(value,note,present) FROM (" + edgeSource + ")");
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
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
  }
  std::vector<Node> nodes(const std::string& text) {
    const auto result = connection->Query(text, "read");
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
    std::vector<Node> rows;
    const auto& response = result.value().response();
    for (size_t i = 0; i < response.row_count(); ++i)
      rows.emplace_back(response.arrays(0).int64_array().values(i),
                        response.arrays(1).double_array().values(i),
                        response.arrays(2).string_array().values(i),
                        response.arrays(3).bool_array().values(i));
    return rows;
  }
  std::vector<Edge> edges(const std::string& text) {
    const auto result = connection->Query(text, "read");
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
    std::vector<Edge> rows;
    const auto& response = result.value().response();
    for (size_t i = 0; i < response.row_count(); ++i)
      rows.emplace_back(response.arrays(0).int64_array().values(i),
                        response.arrays(1).int64_array().values(i),
                        response.arrays(2).double_array().values(i),
                        response.arrays(3).int64_array().values(i),
                        response.arrays(4).bool_array().values(i));
    return rows;
  }
  void check(double first, bool firstPresent = true,
             double second = 8.25, bool secondPresent = true) {
    const auto note = [](double value) { return value > 0.25 ? "seen" : "low"; };
    const auto flag = [](double value) { return value > 0.25 ? 1 : -1; };
    const std::vector<Node> expectedNodes{
        {1, firstPresent ? first : 37.5, firstPresent ? note(first) : "absent", firstPresent},
        {2, secondPresent ? second : 37.5, secondPresent ? note(second) : "absent", secondPresent},
        {3, 37.5, "absent", false}, {4, 37.5, "absent", false}};
    const std::vector<Edge> expectedEdges{
        {1, 1, firstPresent ? first : absentEdge, firstPresent ? flag(first) : 17, firstPresent},
        {1, 2, absentEdge, 17, false},
        {2, 2, secondPresent ? second : absentEdge, secondPresent ? flag(second) : 17, secondPresent},
        {3, 1, absentEdge, 17, false}};
    EXPECT_EQ(nodes("MATCH(c:Carrier) RETURN c.id,c.value,c.note,c.present ORDER BY c.id"), expectedNodes);
    EXPECT_EQ(edges("MATCH(c:Carrier)-[k:K]->(t:Target) RETURN c.id,t.id,k.value,k.note,k.present ORDER BY c.id,t.id"), expectedEdges);
    std::vector<Node> expectedNodeGroups;
    std::vector<Edge> expectedEdgeGroups;
    if (firstPresent) {
      expectedNodeGroups.push_back(expectedNodes[0]);
      expectedEdgeGroups.push_back(expectedEdges[0]);
    }
    if (secondPresent) {
      expectedNodeGroups.push_back(expectedNodes[1]);
      expectedEdgeGroups.push_back(expectedEdges[2]);
    }
    // Independent source aggregation confirms that missing defaults do not
    // create source rows and that row-presence state stays false for absence.
    EXPECT_EQ(nodes(nodeSource + " ORDER BY c.id"), expectedNodeGroups);
    EXPECT_EQ(edges(edgeSource + " ORDER BY c.id,t.id"), expectedEdgeGroups);
    const auto& schema = db->schema();
    const auto carrier = schema.get_vertex_label_id("Carrier");
    const auto target = schema.get_vertex_label_id("Target");
    const auto relation = schema.get_edge_label_id("K");
    const auto& vertexDefaults = schema.get_vertex_default_property_values(carrier);
    const auto& edgeDefaults = schema.get_edge_default_property_values(carrier, target, relation);
    EXPECT_EQ(vertexDefaults.size(), schema.get_vertex_schema(carrier)->property_types.size());
    EXPECT_EQ(edgeDefaults.size(), schema.get_edge_schema(carrier, target, relation)->properties.size());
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
      if (commit) require(txn.Commit(), "Source-default commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void membership(int64_t witness, bool add, bool commit) {
    transaction([&](auto& txn) {
      const auto carrier = txn.schema().get_vertex_label_id("Carrier");
      const auto member = txn.schema().get_vertex_label_id("Witness");
      const auto relation = txn.schema().get_edge_label_id("MEMBER");
      neug::vid_t source, destination;
      require(txn.GetVertexIndex(carrier, neug::Property::from_int64(1), source), "Missing carrier");
      require(txn.GetVertexIndex(member, neug::Property::from_int64(witness), destination), "Missing witness");
      require(add ? txn.AddEdge(carrier, source, member, destination, relation, {})
                  : txn.DeleteEdges(carrier, source, member, destination, relation),
              "Membership change failed");
    }, commit);
  }
  void amount(int64_t witness, double value, bool commit) {
    transaction([&](auto& txn) {
      const auto label = txn.schema().get_vertex_label_id("Witness");
      neug::vid_t vertex;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(witness), vertex), "Missing witness");
      const auto column = txn.schema().get_vertex_schema(label)->get_property_index("amount");
      require(txn.UpdateVertexProperty(label, vertex, column, neug::Property::from_double(value)),
              "Witness amount change failed");
    }, commit);
  }
  std::string directory, nodeSource, edgeSource;
  std::optional<std::string> previousRewrite;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(SourceDefaultTransactions, APInitialAbsenceLastWitnessDeletionAndReload) {
  check(2.25);
  execute("MATCH(w:Witness {id:1}) SET w.amount=-2.0");
  check(-1.75);
  execute("MATCH(c:Carrier {id:1})-[e:MEMBER]->(w:Witness {id:1}) DELETE e");
  check(4.25);
  execute("MATCH(c:Carrier {id:1})-[e:MEMBER]->() DELETE e");
  check(0, false);
  reopen();
  check(0, false);
  execute("MATCH(c:Carrier {id:1}),(w:Witness {id:1}) CREATE(c)-[:MEMBER]->(w)");
  check(-1.75);
  execute("MATCH(c:Carrier {id:2})-[e:MEMBER]->() DELETE e");
  check(-1.75, true, 0, false);
  reopen();
  check(-1.75, true, 0, false);
}

TEST_F(SourceDefaultTransactions, TPPropertyDeleteAddAbortCommitAndReload) {
  check(2.25);
  amount(1, -2.0, false);
  check(2.25);
  amount(1, -2.0, true);
  check(-1.75);
  membership(1, false, false);
  check(-1.75);
  membership(1, false, true);
  check(4.25);
  membership(2, false, false);
  check(4.25);
  membership(2, false, true);
  check(0, false);
  reopen();
  check(0, false);
  membership(1, true, false);
  check(0, false);
  membership(1, true, true);
  check(-1.75);
  reopen();
  check(-1.75);
}

TEST_F(SourceDefaultTransactions, DerivedUnfilledDefaultSurvivesSoftDeletedSlot) {
  execute("CREATE REL TABLE Summary(FROM Carrier TO Target,value INT64)");
  // The FILL projection updates existing keys; its source does not read
  // Summary, so subsequent source refresh owns the derived relationship.
  execute("MATCH(c:Carrier)-[:MEMBER]->(:Witness)-[:DEST]->(t:Target) "
          "WITH DISTINCT c,t CREATE(c)-[:Summary]->(t)");
  execute("FILL Summary(value) FROM (MATCH(c:Carrier)-[:MEMBER]->(w:Witness)"
          "-[:DEST]->(t:Target) WITH c,t,MIN(w.amount) AS n "
          "RETURN c.id,t.id,CAST(n AS INT64)+1)");
  execute("ALTER TABLE Summary ADD spare INT64 DEFAULT 13");
  execute("ALTER TABLE Summary ADD unfilled INT64 DEFAULT 91");
  const auto checkDerived = [&](std::optional<int64_t> first) {
    const auto result = connection->Query(
        "MATCH(c:Carrier)-[s:Summary]->(t:Target) "
        "RETURN c.id,t.id,s.value,s.unfilled ORDER BY c.id,t.id", "read");
    require(static_cast<bool>(result), "Cannot read derived default fixture");
    using Row = std::tuple<int64_t, int64_t, int64_t, int64_t>;
    std::vector<Row> actual, expected;
    const auto& response = result.value().response();
    for (size_t i = 0; i < response.row_count(); ++i)
      actual.emplace_back(response.arrays(0).int64_array().values(i),
                          response.arrays(1).int64_array().values(i),
                          response.arrays(2).int64_array().values(i),
                          response.arrays(3).int64_array().values(i));
    if (first) expected.emplace_back(1, 1, *first, 91);
    expected.emplace_back(2, 2, 9, 91);
    EXPECT_EQ(actual, expected);
  };
  const auto hasSpare = [&] {
    return db->schema().edge_has_property("Carrier", "Target", "Summary", "spare");
  };
  checkDerived(3);
  amount(1, -2.0, false);
  checkDerived(3);
  amount(1, -2.0, true);
  checkDerived(-1);
  const auto deleteSpare = [&](bool commit) {
    transaction([&](auto& txn) {
      require(txn.DeleteEdgeProperties("Carrier", "Target", "Summary", {"spare"}, true).ok(),
              "Cannot stage unused derived column deletion");
      // This witness update leaves MIN unchanged. Commit refresh happens
      // before physical column compaction, while names omit the deleted slot.
      const auto witness = txn.schema().get_vertex_label_id("Witness");
      neug::vid_t id;
      require(txn.GetVertexIndex(witness, neug::Property::from_int64(2), id), "Missing witness");
      const auto column = txn.schema().get_vertex_schema(witness)->get_property_index("amount");
      require(txn.UpdateVertexProperty(witness, id, column, neug::Property::from_double(6.0)),
              "Cannot update the nonwinning witness");
    }, commit);
  };
  deleteSpare(false);
  EXPECT_TRUE(hasSpare());
  checkDerived(-1);
  deleteSpare(true);
  EXPECT_FALSE(hasSpare());
  checkDerived(-1);
  reopen();
  checkDerived(-1);
  membership(1, false, true);
  checkDerived(7);
  membership(2, false, false);
  checkDerived(7);
  membership(2, false, true);
  checkDerived(std::nullopt);
  reopen();
  checkDerived(std::nullopt);
  membership(1, true, true);
  checkDerived(-1);
  reopen();
  checkDerived(-1);
}
}  // namespace
