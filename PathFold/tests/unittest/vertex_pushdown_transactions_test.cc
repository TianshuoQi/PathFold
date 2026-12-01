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
// Functional projection presence is maintained with the complete source path.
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
void require(bool value, const std::string& message) {
  if (!value) throw std::runtime_error(message);
}

class VertexPushdownTransactions : public ::testing::Test {
 protected:
  using Row = std::tuple<int64_t, std::string, bool>;
  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open pushdown fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* value = std::getenv("NEUG_DISABLE_INDEX_REWRITE")) {
      hadRewrite = true;
      previousRewrite = value;
    }
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-functional-presence-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create pushdown fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* query : {
        "CREATE NODE TABLE Person(id INT64 PRIMARY KEY,value STRING,present BOOL DEFAULT false)",
        "CREATE NODE TABLE Place(id INT64 PRIMARY KEY,name STRING)",
        "CREATE REL TABLE Lives(FROM Person TO Place)",
        "CREATE REL TABLE PartOf(FROM Place TO Place)",
        "CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3})",
        "CREATE(:Place {id:10,name:'City A'}),(:Place {id:11,name:'City B'}),"
        "(:Place {id:100,name:'A'}),(:Place {id:101,name:'B'})",
        "MATCH(p:Person),(c:Place) WHERE (p.id=1 AND c.id=10) OR (p.id=2 AND c.id=11) CREATE(p)-[:Lives]->(c)",
        "MATCH(c:Place),(d:Place) WHERE (c.id=10 AND d.id=100) OR (c.id=11 AND d.id=101) CREATE(c)-[:PartOf]->(d)"})
      execute(query);
    source = "MATCH(p:Person)-[l:Lives]->(c:Place)-[h:PartOf]->(d:Place) "
        "/*+ NEUG_ASSUME_FUNCTIONAL_V1 {\"anchor\":\"p\",\"relationships\":["
        "{\"binding\":\"l\",\"types\":[\"Lives\"],\"at_most_one_outgoing\":true,\"at_most_one_incoming\":false},"
        "{\"binding\":\"h\",\"types\":[\"PartOf\"],\"at_most_one_outgoing\":true,\"at_most_one_incoming\":false}]} */ ";
    execute("FILL Person(value,present) FROM (" + source + "RETURN p.id,d.name,true)");
    db->RefreshFillRegistry();
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (hadRewrite) setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewrite.c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void execute(const std::string& text) {
    const auto result = connection->Query(text);
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
  }
  std::vector<Row> rows(const std::string& text) {
    const auto result = connection->Query(text, "read");
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
    const auto& response = result.value().response();
    std::vector<Row> out;
    for (size_t row = 0; row < response.row_count(); ++row)
      out.emplace_back(response.arrays(0).int64_array().values(row),
                       response.arrays(1).string_array().values(row),
                       response.arrays(2).bool_array().values(row));
    return out;
  }
  void check(const std::optional<std::string>& first,
             const std::optional<std::string>& second) {
    const std::vector<Row> all{{1, first.value_or(""), first.has_value()},
                              {2, second.value_or(""), second.has_value()},
                              {3, "", false}};
    EXPECT_EQ(rows("MATCH(p:Person) RETURN p.id,p.value,p.present ORDER BY p.id"), all);
    std::vector<Row> expected;
    for (const auto& row : all) if (std::get<2>(row)) expected.push_back(row);
    EXPECT_EQ(rows(source + "RETURN p.id,d.name,true ORDER BY p.id"), expected);
    EXPECT_EQ(rows("MATCH(p:Person) WHERE p.present=true "
                   "RETURN p.id,p.value,p.present ORDER BY p.id"), expected);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action,
                   bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      action(txn);
      if (commit) require(txn.Commit(), "Pushdown transaction commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void edgeWrite(const std::string& from, int64_t sourceId,
                 const std::string& edgeName, int64_t targetId,
                 bool remove, bool commit) {
    transaction([&](auto& txn) {
      const auto sourceLabel = txn.schema().get_vertex_label_id(from);
      const auto targetLabel = txn.schema().get_vertex_label_id("Place");
      const auto edge = txn.schema().get_edge_label_id(edgeName);
      neug::vid_t a, b;
      require(txn.GetVertexIndex(sourceLabel, neug::Property::from_int64(sourceId), a), "Missing source");
      require(txn.GetVertexIndex(targetLabel, neug::Property::from_int64(targetId), b), "Missing target");
      require(remove ? txn.DeleteEdges(sourceLabel, a, targetLabel, b, edge)
                     : txn.AddEdge(sourceLabel, a, targetLabel, b, edge, {}), "Cannot mutate path");
    }, commit);
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    open();
  }
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
  std::string directory, source, previousRewrite;
  bool hadRewrite = false;
};

TEST_F(VertexPushdownTransactions, APPresenceTracksEitherBrokenHopAndReinsertion) {
  check("A", "B");
  execute("MATCH(p:Person {id:1})-[e:Lives]->(c:Place) DELETE e");
  check(std::nullopt, "B");
  execute("MATCH(p:Person {id:1}),(c:Place {id:11}) CREATE(p)-[:Lives]->(c)");
  check("B", "B");
  execute("MATCH(c:Place {id:11})-[e:PartOf]->(d:Place) DELETE e");
  check(std::nullopt, std::nullopt);
  execute("MATCH(d:Place {id:101}) SET d.name='Updated'");
  check(std::nullopt, std::nullopt);
  execute("MATCH(c:Place {id:11}),(d:Place {id:101}) CREATE(c)-[:PartOf]->(d)");
  check("Updated", "Updated");
  reopen();
  check("Updated", "Updated");
  execute("MATCH(d:Place {id:101}) SET d.name=''");
  check("", "");  // An empty STRING is still a present source row.
  execute("MATCH(p:Person {id:1})-[e:Lives]->(c:Place) DELETE e");
  check(std::nullopt, "");
}

TEST_F(VertexPushdownTransactions, TPPresenceAndValueAbortCommitAndReloadTogether) {
  check("A", "B");
  edgeWrite("Person", 1, "Lives", 10, true, false);
  check("A", "B");
  edgeWrite("Person", 1, "Lives", 10, true, true);
  check(std::nullopt, "B");
  edgeWrite("Person", 1, "Lives", 10, false, false);
  check(std::nullopt, "B");
  edgeWrite("Person", 1, "Lives", 10, false, true);
  check("A", "B");
  edgeWrite("Place", 10, "PartOf", 100, true, false);
  check("A", "B");
  edgeWrite("Place", 10, "PartOf", 100, true, true);
  check(std::nullopt, "B");
  reopen();
  check(std::nullopt, "B");
  edgeWrite("Place", 10, "PartOf", 101, false, true);
  check("B", "B");
  reopen();
  check("B", "B");
  transaction([&](auto& txn) {
    const auto place = txn.schema().get_vertex_label_id("Place");
    neug::vid_t country;
    require(txn.GetVertexIndex(place, neug::Property::from_int64(101), country), "Missing country");
    const auto property = txn.schema().get_vertex_schema(place)->get_property_index("name");
    require(txn.UpdateVertexProperty(place, country, property,
        neug::Property::from_string_view("")), "Cannot store an empty source string");
  }, true);
  check("", "");
  edgeWrite("Person", 1, "Lives", 10, true, true);
  check(std::nullopt, "");
}
}  // namespace
