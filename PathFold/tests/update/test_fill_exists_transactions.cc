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
// Transactional source changes and semi/anti-join aggregates share one undo log.
#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

#include <unistd.h>
#include <filesystem>
#include <iostream>
#include <stdexcept>
#include <string>

namespace {
void require(bool value, const std::string& message) {
  if (!value) throw std::runtime_error(message);
}
int propertyId(const neug::Schema& schema, neug::label_t label,
               const std::string& property) {
  const auto names = schema.get_vertex_property_names(label);
  for (size_t i = 0; i < names.size(); ++i)
    if (names[i] == property) return i;
  throw std::runtime_error("Missing property " + property);
}
auto vertex(neug::UpdateTransaction& txn, const std::string& name, int64_t oid) {
  const auto label = txn.schema().get_vertex_label_id(name);
  neug::vid_t id;
  require(txn.GetVertexIndex(label, neug::Property::from_int64(oid), id),
          "Missing vertex " + name);
  return std::pair{label, id};
}
void check(neug::UpdateTransaction& txn, int64_t anti, int64_t semi,
           int64_t firstGroup, int64_t secondGroup, int64_t thirdGroup = 0) {
  const auto [y, yid] = vertex(txn, "Y", 1);
  for (const auto& expected : {std::pair{"anti", anti}, std::pair{"semi", semi}}) {
    const auto actual = txn.GetVertexProperty(y, yid,
        propertyId(txn.schema(), y, expected.first));
    require(actual.as_int64() == expected.second,
        std::string(expected.first) + " expected " + std::to_string(expected.second) +
        ", got " + actual.to_string());
  }
  const auto d = txn.schema().get_edge_label_id("D");
  for (const auto& expected : {std::pair{1, firstGroup}, std::pair{2, secondGroup},
                               std::pair{3, thirdGroup}}) {
    const auto [x, xid] = vertex(txn, "X", expected.first);
    const auto prop = txn.schema().get_edge_schema(x, y, d)->get_property_index("n");
    auto accessor = txn.GetEdgeDataAccessor(x, y, d, prop);
    for (bool incoming : {false, true}) {
      auto edges = incoming
          ? txn.GetGenericIncomingGraphView(y, x, d).get_edges(yid)
          : txn.GetGenericOutgoingGraphView(x, y, d).get_edges(xid);
      size_t count = 0;
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (it.get_vertex() != (incoming ? xid : yid)) continue;
        ++count;
        require(accessor.get_data(it).as_int64() == expected.second,
                "Wrong derived anti count");
      }
      require(count == (expected.second > 0 ? 1u : 0u),
              "Wrong derived anti group presence");
    }
  }
}
}  // namespace

int main() {
  auto path = (std::filesystem::temp_directory_path() / "pathfold_exists_txn_XXXXXX").string();
  require(mkdtemp(path.data()) != nullptr, "Cannot create test directory");
  std::string phase = "setup";
  try {
    neug::NeugDB db;
    neug::NeugDBConfig config(path);
    config.memory_level = 1;
    config.checkpoint_on_close = true;
    db.Open(config);
    auto conn = db.Connect();
    for (const auto* query : {
        "CREATE NODE TABLE X(id INT64 PRIMARY KEY, x INT64 DEFAULT 1)",
        "CREATE NODE TABLE Y(id INT64 PRIMARY KEY, anti INT64 DEFAULT 0, semi INT64 DEFAULT 0)",
        "CREATE REL TABLE XY(FROM X TO Y, MANY_MANY)",
        "CREATE REL TABLE BlockXY(FROM X TO Y, MANY_MANY)",
        "CREATE REL TABLE D(FROM X TO Y, n INT64, MANY_MANY)",
        "CREATE (:X {id:1}), (:X {id:2}), (:Y {id:1})",
        "MATCH (x:X), (y:Y) CREATE (x)-[:XY]->(y)",
        "MATCH (x:X {id:1}), (y:Y) CREATE (x)-[:XY]->(y), (x)-[:BlockXY]->(y), (x)-[:BlockXY]->(y)",
        "FILL Y(anti) FROM (MATCH (x:X)-[:XY]->(y:Y) WHERE x.x>0 AND NOT EXISTS { MATCH (x)-[:BlockXY]->(y) } RETURN y.id, COUNT(*))",
        "FILL Y(semi) FROM (MATCH (x:X)-[:XY]->(y:Y) WHERE EXISTS { MATCH (x)-[:BlockXY]->(y) } RETURN y.id, COUNT(*))",
        "FILL D() FROM (MATCH (x:X)-[:XY]->(y:Y) WHERE x.x>0 AND NOT EXISTS { MATCH (x)-[:BlockXY]->(y) } RETURN x.id, y.id, COUNT(*))",
        "CREATE (:X {id:3})"}) {
      phase = query;
      const auto result = conn->Query(query);
      require(static_cast<bool>(result), result ? "" : result.error().error_message());
    }
    db.RefreshFillRegistry();
    {
      auto service = std::make_shared<neug::NeugDBService>(db);
      auto session = service->AcquireSession();
      {
        phase = "new vertex after FILL, derived CSR growth, abort";
        auto txn = session->GetUpdateTransaction();
        check(txn, 1, 2, 0, 1);
        const auto [x, xid] = vertex(txn, "X", 3);
        const auto [y, yid] = vertex(txn, "Y", 1);
        require(txn.AddEdge(x, xid, y, yid,
            txn.schema().get_edge_label_id("XY"), {}), "New source edge failed");
        check(txn, 2, 2, 0, 1, 1);
        txn.Abort();
      }
      {
        phase = "first and parallel witness insert, derived group retraction, abort";
        auto txn = session->GetUpdateTransaction();
        check(txn, 1, 2, 0, 1);
        const auto [x, xid] = vertex(txn, "X", 2);
        const auto [y, yid] = vertex(txn, "Y", 1);
        const auto edge = txn.schema().get_edge_label_id("BlockXY");
        require(txn.AddEdge(x, xid, y, yid, edge, {}), "First witness failed");
        check(txn, 0, 3, 0, 0);
        require(txn.AddEdge(x, xid, y, yid, edge, {}), "Parallel witness failed");
        check(txn, 0, 3, 0, 0);
        txn.Abort();
      }
      {
        phase = "last witness deletion, new derived group, abort";
        auto txn = session->GetUpdateTransaction();
        check(txn, 1, 2, 0, 1);
        const auto [x, xid] = vertex(txn, "X", 1);
        const auto [y, yid] = vertex(txn, "Y", 1);
        require(txn.DeleteEdges(x, xid, y, yid,
            txn.schema().get_edge_label_id("BlockXY")), "Deletion failed");
        check(txn, 3, 0, 2, 1);
        txn.Abort();
      }
      {
        phase = "outer and scalar changes, abort";
        auto txn = session->GetUpdateTransaction();
        check(txn, 1, 2, 0, 1);
        const auto [x, xid] = vertex(txn, "X", 2);
        const auto [y, yid] = vertex(txn, "Y", 1);
        require(txn.AddEdge(x, xid, y, yid,
            txn.schema().get_edge_label_id("XY"), {}), "Outer insertion failed");
        check(txn, 2, 2, 0, 2);
        require(txn.UpdateVertexProperty(x, xid, propertyId(txn.schema(), x, "x"),
            neug::Property::from_int64(0)), "Scalar update failed");
        check(txn, 0, 2, 0, 0);
        txn.Abort();
      }
      {
        phase = "rollback restoration and committed inner witness";
        auto txn = session->GetUpdateTransaction();
        check(txn, 1, 2, 0, 1);
        const auto [x, xid] = vertex(txn, "X", 2);
        const auto [y, yid] = vertex(txn, "Y", 1);
        require(txn.AddEdge(x, xid, y, yid,
            txn.schema().get_edge_label_id("BlockXY"), {}), "Commit insert failed");
        check(txn, 0, 3, 0, 0);
        txn.Commit();
      }
      {
        auto txn = session->GetUpdateTransaction();
        check(txn, 0, 3, 0, 0);
        txn.Abort();
      }
    }
    conn.reset();
    db.Close();
    std::filesystem::remove_all(path);
    std::cout << "PASS: correlated EXISTS/NOT EXISTS, parallel witnesses, node and derived aggregates, abort and commit\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL during " << phase << ": " << error.what()
              << " (database retained at " << path << ")\n";
    return 1;
  }
}
