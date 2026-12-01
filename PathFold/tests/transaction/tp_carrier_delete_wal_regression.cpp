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
// A carrier deletion may first maintain columns on that same edge. Replay must
// apply those property records before removing the carrier's visible
// occurrence.
#include <unistd.h>

#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <functional>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "neug/execution/execute/query_cache.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/wal.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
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

class Fixture {
 public:
  explicit Fixture(const std::string& message_type = "") {
    auto path = (std::filesystem::temp_directory_path() / "neug-tp-carrier-wal-XXXXXX").string();
    require(mkdtemp(path.data()) != nullptr, "mkdtemp failed");
    directory = path;
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    config.checkpoint_after_recovery = false;
    require(db.Open(config), "database open failed");
    connection = db.Connect();
    std::vector<std::string> queries;
    if (message_type.empty()) {
      queries = {
          "CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
          "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
          "CREATE REL TABLE R(FROM A TO B)",
          "CREATE REL TABLE K(FROM A TO B, n INT64 DEFAULT 0, weight DOUBLE "
          "DEFAULT 1.0)",
          "CREATE (:A {id:1}),(:A {id:2}),(:B {id:1}),(:B {id:2})",
          // Seed the two known endpoint pairs directly; this fixture tests
          // maintenance and WAL replay independently of equality-join plans.
          "MATCH(a:A {id:1}),(b:B {id:1}) "
          "CREATE(a)-[:R]->(b),(a)-[:R]->(b),(a)-[:K]->(b)",
          "MATCH(a:A {id:2}),(b:B {id:2}) "
          "CREATE(a)-[:R]->(b),(a)-[:R]->(b),(a)-[:K]->(b)",
          "FILL K(n) FROM (MATCH(a:A)-[k:K]->(b:B),(a)-[:R]->(b) RETURN "
          "a.id,b.id,count(*))",
          "FILL K(weight) FROM (MATCH(a:A)-[k:K]->(b:B),(a)-[:R]->(b) RETURN "
          "a.id,b.id,1.0/(sum(1)+1.0))"};
    } else {
      queries = {
          "CREATE NODE TABLE PLACE(id INT64 PRIMARY KEY)",
          "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY, likeCount INT64 "
          "DEFAULT 0)",
          "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
          "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
          "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO "
          "PERSON)",
          "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
          "CREATE REL TABLE LIKES(FROM PERSON TO COMMENT, FROM PERSON TO POST)",
          "CREATE (:PLACE {id:1}),(:PERSON {id:1}),(:PERSON {id:2}),"
          "(:COMMENT {id:1}),(:COMMENT {id:2}),(:POST {id:1}),(:POST {id:2})",
          "MATCH(p:PERSON),(place:PLACE) CREATE(p)-[:ISLOCATEDIN]->(place)",
          "MATCH(p:PERSON {id:1}),(m:" + message_type +
              " {id:1}) "
              "CREATE(p)-[:LIKES]->(m),(m)-[:HASCREATOR]->(p)",
          "MATCH(p:PERSON {id:2}),(m:" + message_type +
              " {id:2}) "
              "CREATE(p)-[:LIKES]->(m),(m)-[:HASCREATOR]->(p)",
          // Keep the real BI6 shape so anchored execution can select its
          // creator-likes degree operator, including both message labels.
          "FILL PERSON(likeCount) FROM (MATCH (person2)<-[:HASCREATOR]-"
          "(message2:COMMENT:POST)<-[like:LIKES]-(person3:Person) "
          "RETURN person2.id,count(person3))"};
    }
    for (const auto& query : queries) {
      const auto result = connection->Query(query);
      require(static_cast<bool>(result),
              result ? "" : "Fixture query failed: " + query + ": " +
                                 result.error().ToString());
    }
    db.RefreshFillRegistry();
    if (message_type.empty()) {
      a = db.schema().get_vertex_label_id("A");
      b = db.schema().get_vertex_label_id("B");
      r = db.schema().get_edge_label_id("R");
      k = db.schema().get_edge_label_id("K");
    }
    versions.init_ts(0, 1);
    cache =
        std::make_unique<neug::execution::LocalQueryCache>(db.GetQueryCache());
  }
  ~Fixture() {
    connection.reset();
    db.Close();
    std::filesystem::remove_all(directory);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action,
                   bool commit = true) {
    neug::UpdateTransaction tx(db.graph(), allocator, wal, versions, *cache,
                               versions.acquire_update_timestamp(),
                               &db.getFillIndexRegistry());
    action(tx);
    if (commit)
      require(tx.Commit(), "commit failed");
    else
      tx.Abort();
  }
  std::vector<std::string> snapshot(neug::timestamp_t ts) {
    std::vector<std::string> result;
    for (auto edge : {r, k}) {
      for (bool outgoing : {true, false}) {
        const auto view =
            outgoing ? db.graph().GetGenericOutgoingGraphView(a, b, edge, ts)
                     : db.graph().GetGenericIncomingGraphView(b, a, edge, ts);
        for (neug::vid_t source = 0; source < 2; ++source) {
          const auto adjacent = view.get_edges(source);
          for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
            std::string row =
                std::to_string(edge) + ":" + std::to_string(outgoing) + ":" +
                std::to_string(source) + ":" + std::to_string(it.get_vertex());
            for (size_t col = 0;
                 col < db.schema().get_edge_properties(a, b, edge).size();
                 ++col)
              row += ":" + db.graph()
                               .GetEdgeDataAccessor(a, b, edge, col)
                               .get_data(it)
                               .to_string();
            result.push_back(std::move(row));
          }
        }
      }
    }
    std::sort(result.begin(), result.end());
    return result;
  }
  std::string directory;
  neug::NeugDB db;
  std::shared_ptr<neug::Connection> connection;
  neug::Allocator allocator{neug::MemoryStrategy::kMemoryOnly, ""};
  neug::TPVersionManager versions;
  MemoryWal wal;
  std::unique_ptr<neug::execution::LocalQueryCache> cache;
  neug::label_t a{}, b{}, r{}, k{};
};

void check_delete_path(const std::string& path) {
  Fixture original, recovered;
  const auto initial = original.snapshot(0);
  const auto remove = [&](neug::UpdateTransaction& tx) {
    // First update a surviving carrier via its source, so the recovered graph
    // must retain genuine maintenance records as well as the deletion.
    require(tx.AddEdge(original.a, 1, original.b, 1, original.r, {}),
            "source insertion failed");
    if (path == "DeleteEdge") {
      const auto edges =
          tx.GetGenericOutgoingGraphView(original.a, original.b, original.k)
              .get_edges(0);
      require(tx.DeleteEdge(original.a, 0, original.b, 0, original.k,
                            edges.begin().get_offset(), -1),
              "DeleteEdge failed");
    } else if (path == "DeleteEdges") {
      require(tx.DeleteEdges(original.a, 0, original.b, 0, original.k),
              "DeleteEdges failed");
    } else if (path == "PhysicalBatchDeleteEdges") {
      const auto edges =
          tx.GetGenericOutgoingGraphView(original.a, original.b, original.k)
              .get_edges(0);
      require(tx.BatchDeleteEdges(original.a, original.b, original.k,
                                  {{0, edges.begin().get_offset()}}, {{0, -1}})
                  .ok(),
              "Physical BatchDeleteEdges failed");
    } else {
      require(tx.BatchDeleteEdges(original.a, original.b, original.k, {{0, 0}})
                  .ok(),
              "BatchDeleteEdges failed");
    }
  };
  original.transaction(remove, false);
  require(original.snapshot(neug::MAX_TIMESTAMP) == initial,
          "Carrier delete abort changed graph/indexes");
  original.transaction(remove);
  neug::timestamp_t last = 0;
  for (auto& record : original.wal.records) {
    neug::WalHeader header;
    std::memcpy(&header, record.data(), sizeof(header));
    neug::UpdateTransaction::IngestWal(
        recovered.db.graph(), recovered.directory, header.timestamp,
        record.data() + sizeof(header), header.length, recovered.allocator);
    last = header.timestamp;
  }
  require(original.snapshot(last) == recovered.snapshot(last),
          "Recovered carrier graph/indexes differ for " + path);
  const auto live = recovered.db.graph().GetGenericOutgoingGraphView(
      recovered.a, recovered.b, recovered.k, last);
  require(live.get_edges(0).begin() == live.get_edges(0).end(),
          "Deleted carrier survived replay");
  const auto surviving = live.get_edges(1);
  require(surviving.begin() != surviving.end(),
          "Unrelated carrier vanished during replay");
  require(recovered.db.graph()
                  .GetEdgeDataAccessor(recovered.a, recovered.b, recovered.k, 0)
                  .get_data(surviving.begin())
                  .as_int64() == 3,
          "Surviving carrier COUNT differs");
  require(recovered.db.graph()
                  .GetEdgeDataAccessor(recovered.a, recovered.b, recovered.k, 1)
                  .get_data(surviving.begin())
                  .as_double() == 0.25,
          "Surviving carrier finalizer differs");
  std::cout << "PASS " << path
            << " carrier COUNT/finalizer, abort and WAL replay\n";
}

void check_relation_output_ordering() {
  Fixture fixture;
  for (const auto& query : {
           "CREATE REL TABLE D(FROM A TO B)",
           "CREATE REL TABLE D2(FROM A TO B)",
           "FILL D() FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.id)",
           "FILL D2() FROM (MATCH(a:A)-[:D]->(b:B) RETURN a.id,b.id)",
           "ALTER TABLE K ADD via_d INT64 DEFAULT 0",
           "ALTER TABLE K ADD from_n INT64 DEFAULT 0",
           "ALTER TABLE K ADD other_count INT64 DEFAULT 0",
           "FILL K(via_d) FROM (MATCH(a:A)-[k:K]->(b:B),"
           "(a)-[:R]->(w:B)<-[:D2]-(x:A) "
           "RETURN a.id,b.id,count(*))",
           "FILL K(other_count) FROM (MATCH(a:A)-[k:K]->(b:B),"
           "(a)-[:R]->(b) RETURN a.id,b.id,count(b))"}) {
    const auto result = fixture.connection->Query(query);
    require(static_cast<bool>(result),
            result ? "" : std::string("Ordering fixture query failed: ") +
                               query + ": " + result.error().ToString());
  }
  // Exercise property and membership dependencies across both source
  // recomputation and native maintainers.
  const auto propertyReader = fixture.connection->Query(
      "FILL K(from_n) FROM (MATCH(a:A)-[k:K]->(b:B),"
      "(a)-[:R]->(b) RETURN a.id,b.id,sum(k.n))");
  require(static_cast<bool>(propertyReader),
          propertyReader ? "" : propertyReader.error().ToString());
  fixture.db.RefreshFillRegistry();
  auto& registry = fixture.db.getFillIndexRegistry();
  const auto subscribers =
      registry.GetMaintainers(fixture.r, fixture.a, fixture.b);
  const auto find = [&](const std::string& target) {
    const auto it = std::find_if(subscribers.begin(), subscribers.end(),
        [&](const auto& maintainer) {
          auto name = maintainer->target_name();
          std::transform(name.begin(), name.end(), name.begin(),
                         [](unsigned char c) { return std::toupper(c); });
          return name == target;
        });
    require(it != subscribers.end(), "Missing ordering fixture target " + target);
    return *it;
  };
  const std::vector<std::shared_ptr<neug::PatternMaterializedIndex>> indexes{
      find("D()"), find("K(VIA_D)"), find("K(N)"), find("K(WEIGHT)"),
      find("K(OTHER_COUNT)")};
  const auto position = [&](const auto& ordered, size_t index) {
    return std::find(ordered.begin(), ordered.end(), indexes[index]) -
           ordered.begin();
  };
  // The K(via_d) definition is a simple path with four distinct pattern
  // variables, so it needs neither correlated EXISTS nor a three-edge
  // same-endpoint Intersect plan. D2 does not subscribe to R: its intermediate
  // dependency must still order D and K(via_d), even with independent property
  // FILLs on the same K carrier.
  std::vector<size_t> permutation{0, 1, 2, 3, 4};
  size_t checked = 0;
  do {
    std::vector<std::shared_ptr<neug::PatternMaterializedIndex>> input;
    for (const auto i : permutation) input.push_back(indexes[i]);
    for (const bool insert : {false, true}) {
      const auto ordered = registry.OrderMaintainersForMutation(input, insert);
      require((position(ordered, 0) < position(ordered, 1)) == !insert,
              "Shared carrier properties hid transitive D -> D2 -> K(via_d) "
              "ordering");
      ++checked;
    }
  } while (std::next_permutation(permutation.begin(), permutation.end()));

  for (const bool insert : {false, true}) {
    const std::vector<std::shared_ptr<neug::PatternMaterializedIndex>> independent{
        indexes[3], indexes[2]};
    require(registry.OrderMaintainersForMutation(independent, insert) == independent,
            "Independent carrier properties lost stable ordering");
  }
  // These properties still require the source tables to precede their carrier
  // during vertex deletion. Membership/property separation must not remove
  // that distinct source-to-carrier lifetime dependency.
  const auto d = fixture.db.schema().get_edge_label_id("D");
  const auto d2 = fixture.db.schema().get_edge_label_id("D2");
  const auto tables = registry.OrderEdgeTablesForDeletion(
      {{fixture.k, fixture.a, fixture.b}, {d2, fixture.a, fixture.b},
       {d, fixture.a, fixture.b}, {fixture.r, fixture.a, fixture.b}});
  require(tables.size() == 4 && tables[0].edge_label == fixture.r &&
              tables[1].edge_label == d && tables[2].edge_label == d2 &&
              tables[3].edge_label == fixture.k,
          "Vertex deletion lost source-before-carrier ordering");
  std::cout << "PASS relation output ordering: " << checked
            << " insert/delete permutations, independent properties and "
               "source-before-carrier lifetime\n";
}

class ScopedEnvironment {
 public:
  ScopedEnvironment(const char* name, const char* value) : name_(name) {
    if (const auto* previous = std::getenv(name)) {
      present_ = true;
      previous_ = previous;
    }
    if (value)
      setenv(name, value, 1);
    else
      unsetenv(name);
  }
  ~ScopedEnvironment() {
    if (present_)
      setenv(name_.c_str(), previous_.c_str(), 1);
    else
      unsetenv(name_.c_str());
  }

 private:
  std::string name_;
  std::string previous_;
  bool present_{false};
};

// Compare both CSR directions, live vertices and every materialized/hidden
// property. Logical endpoint keys allow committed WAL replay to use a fresh
// baseline without inheriting the aborted transaction's physical slots.
std::vector<std::string> creator_likes_snapshot(Fixture& fixture) {
  auto& graph = fixture.db.graph();
  const auto& schema = graph.schema();
  std::vector<std::string> rows;
  for (const auto label : schema.get_vertex_label_ids()) {
    const auto names = schema.get_vertex_property_names(label);
    for (const auto vertex : graph.GetVertexSet(label, neug::MAX_TIMESTAMP)) {
      std::string row =
          "V:" + std::to_string(label) + ":" + std::to_string(vertex);
      for (const auto& name : names)
        row +=
            ":" +
            graph.GetVertexPropertyColumn(label, name)->get(vertex).to_string();
      rows.push_back(std::move(row));
    }
  }
  for (const auto source : schema.get_vertex_label_ids()) {
    for (const auto destination : schema.get_vertex_label_ids()) {
      for (neug::label_t edge = 0; edge < schema.edge_label_frontier();
           ++edge) {
        if (!schema.edge_label_valid(edge) ||
            !schema.exist(source, destination, edge))
          continue;
        for (const bool outgoing : {true, false}) {
          const auto view =
              outgoing ? graph.GetGenericOutgoingGraphView(
                             source, destination, edge, neug::MAX_TIMESTAMP)
                       : graph.GetGenericIncomingGraphView(
                             destination, source, edge, neug::MAX_TIMESTAMP);
          const auto owner = outgoing ? source : destination;
          // Include adjacency owned by deleted vertices too: a dangling
          // occurrence is a source-graph failure even if no query reaches it.
          for (neug::vid_t vertex = 0; vertex < graph.LidNum(owner); ++vertex) {
            const auto edges = view.get_edges(vertex);
            for (auto it = edges.begin(); it != edges.end(); ++it) {
              std::string row = "E:" + std::to_string(source) + ":" +
                                std::to_string(destination) + ":" +
                                std::to_string(edge) + ":" +
                                std::to_string(outgoing) + ":" +
                                std::to_string(vertex) + ":" +
                                std::to_string(it.get_vertex());
              for (size_t col = 0;
                   col <
                   schema.get_edge_properties(source, destination, edge).size();
                   ++col)
                row += ":" +
                       graph.GetEdgeDataAccessor(source, destination, edge, col)
                           .get_data(it)
                           .to_string();
              rows.push_back(std::move(row));
            }
          }
        }
      }
    }
  }
  std::sort(rows.begin(), rows.end());
  return rows;
}

void check_creator_likes_delete(const std::string& message_type,
                                bool delete_person, bool fallback) {
  ScopedEnvironment mode("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE",
                         fallback ? "1" : nullptr);
  // Correctness must hold by default; the old opt-in flag masked the defect.
  ScopedEnvironment strict("NEUG_STRICT_DELTA_DEGREE_VISIBILITY", nullptr);
  Fixture original(message_type), recovered(message_type);
  auto& graph = original.db.graph();
  const auto& schema = graph.schema();
  const auto person = schema.get_vertex_label_id("PERSON");
  const auto message = schema.get_vertex_label_id(message_type);
  const auto place = schema.get_vertex_label_id("PLACE");
  const auto likes = schema.get_edge_label_id("LIKES");
  const auto creator = schema.get_edge_label_id("HASCREATOR");
  const auto location = schema.get_edge_label_id("ISLOCATEDIN");
  const auto count = [&](neug::vid_t vertex) {
    return graph.GetVertexPropertyColumn(person, "likeCount")
        ->get(vertex)
        .as_int64();
  };
  require(count(0) == 1 && count(1) == 1,
          "Creator-likes baseline did not count both self-likes");
  const auto baseline = creator_likes_snapshot(original);
  require(creator_likes_snapshot(recovered) == baseline,
          "Creator-likes recovery baseline differs");
  const auto remove = [&](neug::UpdateTransaction& tx) {
    if (delete_person) {
      require(tx.DeleteEdges(person, 0, place, 0, location),
              "Preceding ISLOCATEDIN delete failed");
      require(tx.DeleteVertex(person, 0), "Self-liking PERSON delete failed");
    } else {
      require(tx.DeleteEdges(person, 0, message, 0, likes),
              "First LIKES delete failed");
      require(count(0) == 0, "LIKES delete did not retract its contribution");
      // The same adjacency still contains a physical slot for the removed
      // LIKE. HASCREATOR must use zero visible likes, not subtract it again.
      require(tx.DeleteEdges(message, 0, person, 0, creator),
              "Following HASCREATOR delete failed");
      require(count(0) == 0, "HASCREATOR retracted a deleted LIKE twice");
    }
    require(count(1) == 1, "An unrelated creator's likeCount changed");
  };
  original.transaction(remove, false);
  require(creator_likes_snapshot(original) == baseline,
          "Creator-likes explicit abort changed source or materialized state");
  bool injected = false;
  try {
    // Legacy opt-out must not disable visibility: repeat the complete delete
    // with the flag explicitly set to 0 before testing exception rollback.
    ScopedEnvironment forced_zero("NEUG_STRICT_DELTA_DEGREE_VISIBILITY", "0");
    original.transaction([&](auto& tx) {
      remove(tx);
      injected = true;
      throw std::runtime_error("Injected creator-likes exception after delete");
    });
  } catch (const std::exception&) {
    require(injected,
            "Creator-likes deletion failed before exception injection");
  }
  require(injected && creator_likes_snapshot(original) == baseline,
          "Creator-likes exception abort changed source or materialized state");
  require(original.wal.records.empty(), "An aborted delete was written to WAL");
  original.transaction(remove);
  require(graph.IsValidLid(person, 0, neug::MAX_TIMESTAMP) == !delete_person,
          "Creator vertex liveness differs after commit");
  require(graph.IsValidLid(person, 1, neug::MAX_TIMESTAMP) && count(1) == 1,
          "Surviving creator/index differs after commit");
  for (auto& record : original.wal.records) {
    neug::WalHeader header;
    std::memcpy(&header, record.data(), sizeof(header));
    neug::UpdateTransaction::IngestWal(
        recovered.db.graph(), recovered.directory, header.timestamp,
        record.data() + sizeof(header), header.length, recovered.allocator);
  }
  require(creator_likes_snapshot(original) == creator_likes_snapshot(recovered),
          "Creator-likes source/index state differs after WAL replay");
  std::cout << "PASS " << message_type << " creator-likes "
            << (delete_person ? "DeleteVertex" : "LIKES-then-HASCREATOR")
            << (fallback ? " fallback" : " anchored")
            << " commit, explicit/exception abort and WAL replay\n";
}
}  // namespace

int main() {
  try {
    setenv("NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS", "1", 1);
    check_relation_output_ordering();
    for (const auto* path : {"DeleteEdge", "DeleteEdges", "BatchDeleteEdges",
                             "PhysicalBatchDeleteEdges"})
      check_delete_path(path);
    for (const auto* message : {"POST", "COMMENT"})
      for (const bool fallback : {false, true})
        for (const bool delete_person : {false, true})
          check_creator_likes_delete(message, delete_person, fallback);
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL " << error.what() << '\n';
    return 1;
  }
}
