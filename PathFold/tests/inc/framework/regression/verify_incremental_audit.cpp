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
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/common/serializer/buffered_reader.h"
#include "neug/compiler/common/serializer/buffered_serializer.h"
// Independent small-graph counterexamples from the October 30 maintenance
// audit.
#include <poll.h>
#include <sys/wait.h>
#include <unistd.h>
#include <csignal>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <utility>
#include "framework/typed_scalar_results.h"
#include "framework/test_common.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/wal/local_wal_writer.h"
#include <string_view>

namespace {
void require(bool ok, const std::string& message) {
  if (!ok)
    throw std::runtime_error(message);
}
struct Graph {
  neug::NeugDB db;
  std::shared_ptr<neug::Connection> conn;
  Graph(const std::string& path, bool durable = false) {
    neug::NeugDBConfig config(path);
    config.thread_num = 1;
    config.checkpoint_on_close = durable;
    config.compact_on_close = false;
    config.memory_level = 0;
    db.Open(config);
    conn = db.Connect();
  }
  ~Graph() {
    conn->Close();
    db.Close();
  }
  neug::QueryResult run(const std::string& q) {
    auto result = conn->Query(q);
    require(bool(result),
            q + (result ? "" : ": " + result.error().error_message()));
    return std::move(result.value());
  }
  void setup(std::initializer_list<const char*> queries) {
    for (const auto* q : queries)
      run(q);
  }
  void expect(const std::string& q, std::initializer_list<int64_t> expected) {
    auto result = run(q);
    require(result.length() == expected.size(), q + ": row count");
    size_t i = 0;
    for (auto value : expected)
      require(result.response().arrays(0).int64_array().values(i++) == value,
              q + ": expected " + std::to_string(value));
  }
  int64_t value(const std::string& label, int64_t id, const std::string& name) {
    const auto l = db.schema().get_vertex_label_id(label);
    neug::vid_t vid;
    require(db.graph().get_lid(l, neug::Property::from_int64(id), vid, 0),
            "missing vertex");
    auto p = db.schema().get_vertex_schema(l)->get_property_index(name);
    return db.graph().GetVertexPropertyColumn(l, p)->get_prop(vid).as_int64();
  }
  std::string textValue(const std::string& label, int64_t id, const std::string& name) {
    const auto l = db.schema().get_vertex_label_id(label);
    neug::vid_t vid;
    require(db.graph().get_lid(l, neug::Property::from_int64(id), vid, 0),
            "missing vertex");
    const auto p = db.schema().get_vertex_schema(l)->get_property_index(name);
    return std::string(db.graph().GetVertexPropertyColumn(l, p)->get_prop(vid).as_string_view());
  }
};
void undirected(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO A,w INT64)",
           "CREATE (:A {id:1}),(:A {id:2}),(:A {id:3})",
           "MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R {w:1}]->(b)",
           "FILL A(c) FROM (MATCH(a:A)-[r:R]-(b:A) WHERE r.w>5 RETURN "
           "a.id,count(b))"});
  for (auto w : {10, 1, 12}) {
    g.run("MATCH ()-[r:R]->() SET r.w=" + std::to_string(w));
    require(g.value("A", 1, "c") == (w > 5) &&
                g.value("A", 2, "c") == (w > 5) && g.value("A", 3, "c") == 0,
            "A16: undirected property delta");
  }
}
void renamedReplyTree(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE U(id INT64, hits INT64 DEFAULT 0, PRIMARY KEY(id))",
      "CREATE NODE TABLE C(id INT64, text STRING, span INT64, createdAt TIMESTAMP, PRIMARY KEY(id))",
      "CREATE NODE TABLE P(id INT64, text STRING, span INT64, createdAt TIMESTAMP, locale STRING, PRIMARY KEY(id))",
      "CREATE REL TABLE AUTHOR(FROM C TO U, FROM P TO U)",
      "CREATE REL TABLE PARENT(FROM C TO C, FROM C TO P)",
      "CREATE (:U{id:1}),(:P{id:10,text:'root',span:4,createdAt:TIMESTAMP('2013-01-01'),locale:'en'}),"
      "(:C{id:20,text:'reply',span:5,createdAt:TIMESTAMP('2013-01-02')})",
      "MATCH (u:U{id:1}),(p:P{id:10}),(c:C{id:20}) "
      "CREATE (p)-[:AUTHOR]->(u),(c)-[:AUTHOR]->(u),(c)-[:PARENT]->(p)",
      "FILL U(hits) FROM ("
      "MATCH (owner:U)<-[:AUTHOR]-(msg:C:P)-[:PARENT*0..]->(root:P) "
      "WHERE msg.text IS NOT NULL AND msg.span < 100 "
      "AND msg.createdAt > TIMESTAMP('2012-01-01') "
      "AND root.locale IN CAST(['en'] AS STRING[]) "
      "RETURN owner.id,count(msg))"});
  require(g.value("U", 1, "hits") == 2, "renamed reply initial");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("U(hits)");
  g.run("MATCH (c:C{id:20})-[r:AUTHOR]->(:U) DELETE r");
  require(g.value("U", 1, "hits") == 1, "renamed reply creator deletion");
  g.run("MATCH (c:C{id:20}),(u:U{id:1}) CREATE (c)-[:AUTHOR]->(u)");
  require(g.value("U", 1, "hits") == 2, "renamed reply creator insertion");
  g.run("MATCH (c:C{id:20})-[r:PARENT]->(:P) DELETE r");
  require(g.value("U", 1, "hits") == 1, "renamed reply parent deletion");
  const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("U(hits)");
  require(after.reply_tree_count_batches > before.reply_tree_count_batches,
          "renamed reply uses shape-based count maintenance");
}
void renamedSparseWindow(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE U(id INT64, PRIMARY KEY(id))",
      "CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))",
      "CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))",
      "CREATE NODE TABLE F(id INT64, creationDate TIMESTAMP, PRIMARY KEY(id))",
      "CREATE REL TABLE LINK(FROM U TO U, score DOUBLE DEFAULT 0.0)",
      "CREATE REL TABLE AUTHOR(FROM C TO U, FROM P TO U)",
      "CREATE REL TABLE PARENT(FROM C TO C, FROM C TO P)",
      "CREATE REL TABLE CONTAINS(FROM F TO P)",
      "CREATE (:U{id:1}),(:U{id:2}),(:C{id:20}),(:P{id:10}),"
      "(:F{id:30,creationDate:TIMESTAMP('2013-01-01')})",
      "MATCH (a:U{id:1}),(b:U{id:2}),(c:C{id:20}),(p:P{id:10}),(f:F{id:30}) "
      "CREATE (a)-[:LINK]->(b),(c)-[:AUTHOR]->(a),(p)-[:AUTHOR]->(b),"
      "(c)-[:PARENT]->(p),(f)-[:CONTAINS]->(p)",
      "FILL LINK(score) FROM ("
      "MATCH (left:U)-[:LINK]->(right:U) WITH left,right "
      "MATCH (left)<-[:AUTHOR]-(first:C:P)-[:PARENT]-(second:C:P)-[:AUTHOR]->(right) "
      "WITH left,right,first,second "
      "MATCH (first)-[:PARENT*0..]->(:P)<-[:CONTAINS]-(forum:F) "
      "WHERE forum.creationDate >= TIMESTAMP('2012-01-01') "
      "AND forum.creationDate <= TIMESTAMP('2014-01-01') "
      "RETURN left.id,right.id,"
      "sum(CASE WHEN label(first) = 'P' OR label(second) = 'P' THEN 1.0 ELSE 0.5 END))"});
  auto score = [&] {
    auto result = g.run("MATCH (:U{id:1})-[e:LINK]->(:U{id:2}) RETURN e.score");
    require(result.length() == 1, "renamed sparse window row");
    return result.response().arrays(0).double_array().values(0);
  };
  require(score() == 1.0, "renamed sparse window initial");
  g.run("MATCH (:C{id:20})-[r:PARENT]->(:P{id:10}) DELETE r");
  require(score() == 0.0, "renamed sparse window deletion");
  g.run("MATCH (c:C{id:20}),(p:P{id:10}) CREATE (c)-[:PARENT]->(p)");
  require(score() == 1.0, "renamed sparse window insertion");
}
void physicalBatch(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE N(id INT64,c INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM N TO N)",
           "CREATE (:N {id:1}),(:N {id:2}),(:N {id:3})",
           "MATCH(a:N {id:1}),(b:N {id:2}) CREATE(a)-[:R]->(b)",
           "FILL N(c) FROM (MATCH(a:N)-[:R]->(b:N)-[:R]->(c:N) RETURN "
           "c.id,count(*))"});
  inc_test::DirectMutator mutator(g.db);
  auto& raw = mutator.interface();
  auto n = raw.schema().get_vertex_label_id("N"),
       r = raw.schema().get_edge_label_id("R");
  neug::vid_t one, two, three;
  require(raw.GetVertexIndex(n, neug::Property::from_int64(1), one), "one");
  require(raw.GetVertexIndex(n, neug::Property::from_int64(2), two), "two");
  require(raw.GetVertexIndex(n, neug::Property::from_int64(3), three), "three");
  auto result = raw.BatchAddEdgesByInternalIds(
      n, n, r, {one, two}, {two, three}, nullptr, nullptr, nullptr, 1);
  require(result.ok(), result.ToString());
  require(g.value("N", 3, "c") == 2,
          "A17/A18: parallel batch/repeated occurrence");
  require(raw.BatchDeleteEdges(
                 n, n, r,
                 std::vector<std::tuple<neug::vid_t, neug::vid_t>>{{one, two}})
              .ok(),
          "delete all parallel");
  require(g.value("N", 3, "c") == 0, "A18: delete repeated occurrences");
}
void carrier(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE S(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE T(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE X(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE Y(id INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE K(FROM S TO T,c INT64 DEFAULT 0,ONE_ONE)",
           "CREATE REL TABLE R(FROM S TO X)", "CREATE REL TABLE E(FROM X TO Y)",
           "CREATE REL TABLE F(FROM Y TO T)",
           "CREATE (:S {id:1}),(:T {id:1}),(:X {id:1}),(:Y {id:1})",
           "MATCH(s:S),(x:X),(y:Y),(t:T) "
           "CREATE(s)-[:R]->(x),(s)-[:R]->(x),(x)-[:E]->(y),(x)-[:E]->(y),(y)-["
           ":F]->(t)",
           "FILL K(c) FROM "
           "(MATCH(s:S)-[k:K]->(t:T),(s)-[:R]->(x:X)-[:E]->(y:Y)-[:F]->(t) "
           "RETURN s.id,t.id,count(x))",
           "MATCH(s:S),(t:T) CREATE(s)-[:K]->(t)"});
  g.expect("MATCH ()-[k:K]->() RETURN k.c", {4});
  g.run("MATCH ()-[k:K]->() DELETE k");
  g.expect("MATCH ()-[k:K]->() RETURN k.c", {});
}
void abortProperty(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A {id:1,x:3}),(:B {id:1})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
           "FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))"});
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  {
    neug::EmbeddedTransaction mutation(g.db.graph(), allocator, nullptr,
                                       &g.db.getFillIndexRegistry());
    auto a = g.db.schema().get_vertex_label_id("A");
    neug::vid_t vid;
    require(mutation.transaction.GetVertexIndex(
                a, neug::Property::from_int64(1), vid),
            "source");
    require(mutation.transaction.UpdateVertexProperty(
                a, vid, 0, neug::Property::from_int64(9)),
            "SET");
    require(g.value("B", 1, "v") == 9, "aggregate not updated");
    mutation.transaction.Abort();
  }
  require(g.value("A", 1, "x") == 3 && g.value("B", 1, "v") == 3,
          "A33/A34: abort base + materialization");
}
void pushdownAbort(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B,MANY_ONE)",
           "CREATE (:A {id:1}),(:B {id:1,x:3})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
           "FILL A(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.x)"});
  require(g.value("A", 1, "v") == 3, "pushdown baseline");
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  {
    neug::EmbeddedTransaction mutation(g.db.graph(), allocator, nullptr,
                                       &g.db.getFillIndexRegistry());
    auto b = g.db.schema().get_vertex_label_id("B");
    neug::vid_t vid;
    require(mutation.transaction.GetVertexIndex(
                b, neug::Property::from_int64(1), vid),
            "pushdown source");
    require(mutation.transaction.UpdateVertexProperty(
                b, vid, 0, neug::Property::from_int64(9)),
            "pushdown SET");
    require(g.value("A", 1, "v") == 9, "A34: last-hop property pushdown");
    mutation.transaction.Abort();
  }
  require(g.value("A", 1, "v") == 3 && g.value("B", 1, "x") == 3,
          "A34: pushdown abort");
}
void failedMaintenance(const std::string& path) {
  Graph g(path);
  g.setup(
      {"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,s INT64 DEFAULT "
       "0,PRIMARY KEY(id))",
       "CREATE REL TABLE R(FROM A TO A,w INT64)",
       "CREATE (:A {id:1}),(:A {id:2})",
       "MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R {w:7}]->(b)",
       "FILL A(c) FROM (MATCH(a:A)-[:R]->(b:A) RETURN a.id,count(b))",
       "FILL A(s) FROM (MATCH(a:A)-[e:R]->(b:A) RETURN a.id,sum(e.w))"});
  // Inject an inconsistent count to force a maintenance underflow. The
  // failing statement must restore the source and every other maintained value.
  auto a = g.db.schema().get_vertex_label_id("A");
  neug::vid_t vid;
  require(g.db.graph().get_lid(a, neug::Property::from_int64(1), vid, 0),
          "fault source");
  auto c = g.db.schema().get_vertex_schema(a)->get_property_index("c");
  g.db.graph().UpdateVertexProperty(a, vid, c, neug::Property::from_int64(0),
                                    0);
  auto result = g.conn->Query("MATCH ()-[e:R]->() DELETE e");
  require(!result, "A33: maintenance fault must fail");
  g.expect("MATCH ()-[e:R]->() RETURN e.w", {7});
  require(g.value("A", 1, "s") == 7 && g.value("A", 1, "c") == 0,
          "A33: rollback all materializations");
}
void checkpoint(const std::string& path) {
  {
    Graph g(path, true);
    g.setup({"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,PRIMARY KEY(id))",
             "CREATE REL TABLE R(FROM A TO A,w INT64)",
             "CREATE (:A {id:1}),(:A {id:2}),(:A {id:3})",
             "MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R {w:7}]->(b)",
             "FILL A(c) FROM (MATCH(a:A)-[:R]->(b:A) RETURN a.id,count(b))"});
  }
  {
    Graph g(path, true);
    g.run("MATCH ()-[e:R]->() DELETE e");
    g.run("MATCH(a:A {id:1}),(b:A {id:3}) CREATE(a)-[:R {w:9}]->(b)");
    g.run("MATCH ()-[e:R]->() SET e.w=11");
    require(g.value("A", 1, "c") == 1, "checkpoint before close");
  }
  {
    Graph g(path, true);
    g.expect("MATCH ()-[e:R]->(b:A) RETURN b.id", {3});
    g.expect("MATCH ()-[e:R]->() RETURN e.w", {11});
    require(g.value("A", 1, "c") == 1, "A1: reopened index/base consistency");
  }
}
void nodeOnlyMaintenance(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,x INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE (:A {id:1,x:7})",
           "FILL A(v) FROM (MATCH(a:A) RETURN a.id,a.x)"});
  require(g.value("A", 1, "v") == 7, "A20: initial point projection");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(v)");
  g.run("CREATE (:A {id:2,x:11})");
  const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(v)");
  require(after.source_full_refreshes == before.source_full_refreshes &&
              after.source_keys_evaluated == before.source_keys_evaluated + 1,
          "A20: isolated insertion evaluates its one affected key");
  require(g.value("A", 2, "v") == 11, "A20: isolated vertex insertion");
  g.run("MATCH(a:A {id:1}) SET a.x=9");
  require(g.value("A", 1, "v") == 9, "A20: point property update");
  g.run("MATCH(a:A {id:2}) DELETE a");
  g.expect("MATCH(a:A) RETURN a.id", {1});
  g.run("CREATE (:A {id:2,x:13})");
  require(g.value("A", 2, "v") == 13, "A20: recreated isolated vertex");
  require(g.run("CALL show_indexes() RETURN *").length() == 1,
          "A20: source index remains registered");
}

void directExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,minimum INT64 DEFAULT 0,maximum INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A{id:1}),(:B{id:1,v:5}),(:B{id:2,v:3}),(:B{id:3,v:8}),(:B{id:4,v:6})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "FILL A(minimum) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,min(b.v))",
           "FILL A(maximum) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,max(b.v))"});
  auto check = [&](int64_t minimum, int64_t maximum) {
    require(g.value("A", 1, "minimum") == minimum &&
                g.value("A", 1, "maximum") == maximum,
            "MIN/MAX maintained value");
  };
  check(5, 5);
  const auto minBefore = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  const auto maxBefore = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)");
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(3, 5);
  const auto minAfter = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  const auto maxAfter = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)");
  require(minAfter.source_keys_evaluated == minBefore.source_keys_evaluated &&
              maxAfter.source_keys_evaluated == maxBefore.source_keys_evaluated,
          "MIN/MAX insert must not run a keyed source query");
  g.run("MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(3, 8);
  g.run("MATCH(a:A{id:1}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  const auto beforeUnchangedMin = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  const auto beforeUnchangedMax = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:4}) DELETE r");
  check(3, 8);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)").source_keys_evaluated ==
              beforeUnchangedMin.source_keys_evaluated &&
              g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)").source_keys_evaluated ==
              beforeUnchangedMax.source_keys_evaluated,
          "MIN/MAX non-extreme delete must not run a keyed source query");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:3}) DELETE r");
  check(3, 5);
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  check(5, 5);
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  check(0, 0);
  inc_test::DirectMutator mutator(g.db);
  auto& raw = mutator.interface();
  const auto a = raw.schema().get_vertex_label_id("A");
  const auto b = raw.schema().get_vertex_label_id("B");
  const auto r = raw.schema().get_edge_label_id("R");
  neug::vid_t source;
  require(raw.GetVertexIndex(a, neug::Property::from_int64(1), source),
          "MIN/MAX batch source");
  std::vector<std::tuple<neug::vid_t, neug::vid_t, std::vector<neug::Property>>> batch;
  std::vector<std::tuple<neug::vid_t, neug::vid_t>> endpoints;
  for (const int64_t id : {1, 2, 3}) {
    neug::vid_t destination;
    require(raw.GetVertexIndex(b, neug::Property::from_int64(id), destination),
            "MIN/MAX batch destination");
    batch.emplace_back(source, destination, std::vector<neug::Property>{});
    endpoints.emplace_back(source, destination);
  }
  require(raw.BatchAddEdges(a, b, r, batch).ok(), "MIN/MAX batch insert");
  check(3, 8);
  require(raw.BatchDeleteEdges(a, b, r, endpoints).ok(), "MIN/MAX batch delete");
  check(0, 0);
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(3, 3);
  g.run("MATCH(b:B{id:2}) SET b.v=10");
  check(10, 10);
  g.run("MATCH(b:B{id:2}) SET b.v=3");
  check(3, 3);
}

void multiOutputExtrema(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE A(id INT64,minimum INT64 DEFAULT 0,maximum INT64 DEFAULT 0,PRIMARY KEY(id))",
      "CREATE NODE TABLE B(id INT64,v INT64,PRIMARY KEY(id))",
      "CREATE REL TABLE R(FROM A TO B)",
      "CREATE (:A{id:1}),(:B{id:1,v:5}),(:B{id:2,v:3}),"
      "(:B{id:3,v:8}),(:B{id:4,v:6})",
      "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
      "FILL A(minimum,maximum) FROM (MATCH(a:A)-[:R]->(b:B) "
      "RETURN a.id,min(b.v),max(b.v))"});
  const auto check = [&](int64_t low, int64_t high) {
    require(g.value("A", 1, "minimum") == low &&
                g.value("A", 1, "maximum") == high,
            "multi-output MIN/MAX values");
  };
  check(5, 5);
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming(
      "A(minimum,maximum)");
  for (const int64_t id : {2, 3, 4})
    g.run("MATCH(a:A{id:1}),(b:B{id:" + std::to_string(id) +
          "}) CREATE (a)-[:R]->(b)");
  check(3, 8);
  const auto inserted = g.db.getFillIndexRegistry().GetMaintenanceTiming(
      "A(minimum,maximum)");
  require(inserted.source_keys_evaluated == before.source_keys_evaluated &&
              inserted.generic_extremum_batches > before.generic_extremum_batches,
          "multi-output MIN/MAX insertion compares all columns locally");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:4}) DELETE r");
  check(3, 8);
  const auto nonExtreme = g.db.getFillIndexRegistry().GetMaintenanceTiming(
      "A(minimum,maximum)");
  require(nonExtreme.source_keys_evaluated == inserted.source_keys_evaluated,
          "multi-output non-extreme deletion avoids keyed source");
  g.run("MATCH(b:B{id:1}) SET b.v=7");
  check(3, 8);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum,maximum)")
              .source_keys_evaluated == nonExtreme.source_keys_evaluated,
          "multi-output non-extreme property change avoids keyed source");
  g.run("MATCH(b:B{id:1}) SET b.v=5");
  check(3, 8);
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:3}) DELETE r");
  check(3, 5);
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  check(5, 5);
  g.run("MATCH(b:B{id:1}) SET b.v=10");
  check(10, 10);
}

void recursiveWalkExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,"
           "high INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE (:B{id:1,v:5}),(:B{id:2,v:3}),(:B{id:3,v:8}),"
           "(:B{id:4,v:6})",
           "FILL B(low,high) FROM (MATCH(a:B)-[:R*0..4294967295]->(b:B) "
           "RETURN a.id,min(b.v),max(b.v))"});
  const auto check = [&](int64_t id, int64_t low, int64_t high) {
    require(g.value("B", id, "low") == low &&
                g.value("B", id, "high") == high,
            "recursive walk MIN/MAX values");
  };
  check(1, 5, 5);
  const auto timing = [&] {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  };
  const auto before = timing();
  g.run("MATCH(a:B{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(1, 3, 8);
  const auto inserted = timing();
  require(inserted.source_keys_evaluated == before.source_keys_evaluated &&
              inserted.generic_extremum_batches > before.generic_extremum_batches,
          "recursive walk extrema insertion uses local candidates");
  g.run("MATCH(a:B{id:2}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  check(1, 3, 8);
  const auto beforeNonExtreme = timing();
  g.run("MATCH(a:B{id:2})-[r:R]->(b:B{id:4}) DELETE r");
  check(1, 3, 8);
  require(timing().source_keys_evaluated == beforeNonExtreme.source_keys_evaluated,
          "recursive walk non-extreme deletion avoids keyed source");
  g.run("MATCH(a:B{id:2})-[r:R]->(b:B{id:3}) DELETE r");
  check(1, 3, 5);
  check(2, 3, 3);
}

void recursiveFilteredExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,"
           "high INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE (:B{id:1,v:5}),(:B{id:2,v:3}),(:B{id:3,v:8}),"
           "(:B{id:4,v:6}),(:B{id:5,v:7})",
           "FILL B(low,high) FROM (MATCH(a:B)-[:R*0..4294967295]->(b:B) "
           "WHERE b.v >= 4 RETURN a.id,min(b.v),max(b.v))"});
  const auto check = [&](int64_t id, int64_t low, int64_t high) {
    require(g.value("B", id, "low") == low &&
                g.value("B", id, "high") == high,
            "filtered recursive MIN/MAX values");
  };
  check(1, 5, 5);
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  g.run("MATCH(a:B{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(1, 5, 5);
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(1, 5, 8);
  const auto inserted = g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  require(inserted.generic_extremum_batches > before.generic_extremum_batches &&
              inserted.source_keys_evaluated == before.source_keys_evaluated,
          "filtered recursive insertion uses local extrema candidates");
  g.run("MATCH(a:B{id:2}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  g.run("MATCH(a:B{id:2}),(b:B{id:5}) CREATE (a)-[:R]->(b)");
  check(1, 5, 8);
  const auto nonExtreme = g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  g.run("MATCH(a:B{id:2})-[r:R]->(b:B{id:5}) DELETE r");
  check(1, 5, 8);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)")
              .source_keys_evaluated == nonExtreme.source_keys_evaluated,
          "filtered recursive non-extreme delete avoids keyed source");
}

void groupSourceConstraint(const std::string& path) {
  {
    Graph initial(path, true);
    initial.setup({"CREATE NODE TABLE Child(id INT64,PRIMARY KEY(id))",
                   "CREATE NODE TABLE Root(id INT64,PRIMARY KEY(id))",
                   "CREATE REL TABLE Parent(FROM Child TO Child, FROM Child TO Root, MANY_ONE)",
                   "CREATE (:Child{id:1}),(:Child{id:2}),(:Root{id:3})"});
  }
  // Install the same schema that a fresh bulk import persists and reopen it.
  const auto file = path + "/schema";
  neug::Schema schema;
  {
    std::ifstream input(file, std::ios::binary);
    require(input.good(), "open test schema");
    schema.Deserialize(input);
  }
  const auto parent = schema.get_edge_label_id("Parent");
  require(!schema.has_unique_group_source(parent), "legacy schema remains unconstrained");
  schema.declare_unique_group_source(parent);
  {
    std::ofstream output(file, std::ios::binary);
    schema.Serialize(output);
  }
  Graph graph(path);
  graph.run("MATCH (a:Child{id:1}),(b:Child{id:2}) CREATE (a)-[:Parent]->(b)");
  const auto conflict = graph.conn->Query(
      "MATCH (a:Child{id:1}),(b:Root{id:3}) CREATE (a)-[:Parent]->(b)");
  require(!conflict && conflict.error().error_message().find("unique_group_source") != std::string::npos,
          "group must reject a second parent across tables");
  graph.expect("MATCH (:Child{id:1})-[:Parent]->(p) RETURN p.id", {2});
  graph.run("MATCH (:Child{id:1})-[r:Parent]->(:Child{id:2}) DELETE r");
  graph.run("MATCH (a:Child{id:1}),(b:Root{id:3}) CREATE (a)-[:Parent]->(b)");
  graph.expect("MATCH (:Child{id:1})-[:Parent]->(p) RETURN p.id", {3});
  graph.run("MATCH (c:Child{id:2}),(p:Root{id:3}) CREATE (c)-[:Parent]->(p)");
  graph.run("CREATE REL TABLE Ancestry(FROM Root TO Child)");
  graph.run("FILL Ancestry() FROM (MATCH (c:Child)-[:Parent*0..4294967295]->(p:Root) "
            "RETURN DISTINCT p.id,c.id)");
  graph.run("CREATE (:Child{id:4})");
  graph.run("MATCH (c:Child{id:4}),(p:Child{id:1}) CREATE (c)-[:Parent]->(p)");
  graph.expect("MATCH (:Root{id:3})-[:Ancestry]->(c:Child) RETURN c.id ORDER BY c.id",
               {1,2,4});
}

void boundedRecursiveExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,"
           "high INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE (:B{id:1,v:5}),(:B{id:2,v:3}),(:B{id:3,v:8}),"
           "(:B{id:4,v:12})",
           "FILL B(low,high) FROM (MATCH(a:B)-[:R*1..2]->(b:B) "
           "RETURN a.id,min(b.v),max(b.v))"});
  const auto check = [&](int64_t id, int64_t low, int64_t high) {
    require(g.value("B", id, "low") == low &&
                g.value("B", id, "high") == high,
            "bounded recursive MIN/MAX values");
  };
  check(1, 0, 0);
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  g.run("MATCH(a:B{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(1, 3, 3);
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(1, 3, 8);
  check(2, 8, 8);
  const auto inserted = g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low,high)");
  require(inserted.generic_extremum_batches > before.generic_extremum_batches &&
              inserted.source_keys_evaluated == before.source_keys_evaluated,
          "bounded recursive insertion uses local extrema candidates");
  g.run("MATCH(a:B{id:3}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  check(1, 3, 8);
  check(2, 8, 12);
  g.run("MATCH(a:B{id:3})-[r:R]->(b:B{id:4}) DELETE r");
  check(1, 3, 8);
  check(2, 8, 8);
}

void zeroLowerBoundExtrema(const std::string& path, const std::string& semantics) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE (:B{id:1,v:9}),(:B{id:2,v:6}),(:B{id:3,v:3}),(:B{id:4,v:1})"});
  g.run("FILL B(low) FROM (MATCH(a:B)-[:R* " + semantics +
        " 0..2]->(b:B) RETURN a.id,min(b.v))");
  auto timing = [&] { return g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low)"); };
  const auto before = timing();
  auto edge = [&](int a, int b) {
    g.run("MATCH(a:B{id:" + std::to_string(a) + "}),(b:B{id:" + std::to_string(b) +
          "}) CREATE(a)-[:R]->(b)");
  };
  edge(1, 2);
  edge(2, 1);
  edge(2, 3);
  edge(3, 4);
  require(g.value("B", 1, "low") == 3 && g.value("B", 2, "low") == 1 &&
              g.value("B", 4, "low") == 1,
          "bounded endpoint extrema respect cycles, zero and maximum depth");
  const auto after = timing();
  require(after.generic_extremum_batches > before.generic_extremum_batches &&
              after.source_keys_evaluated == before.source_keys_evaluated,
          "bounded endpoint extrema insertions avoid source re-evaluation");
  g.run("MATCH(:B{id:2})-[r:R]->(:B{id:3}) DELETE r");
  require(g.value("B", 1, "low") == 6 && g.value("B", 2, "low") == 6,
          "deleting the winning path reveals the next endpoint value");
}

void recursiveStepFilteredExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B,w INT64)",
           "CREATE (:B{id:1,v:9}),(:B{id:2,v:7}),(:B{id:3,v:2}),(:B{id:4,v:8})",
           "FILL B(low) FROM (MATCH(a:B)-[:R*1..2(r,n | WHERE r.w > 0)]->(b:B) "
           "RETURN a.id,min(b.v))"});
  auto timing = [&] { return g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low)"); };
  auto insert = [&](int from, int to, int w) {
    g.run("MATCH(a:B{id:" + std::to_string(from) + "}),(b:B{id:" + std::to_string(to) +
          "}) CREATE(a)-[:R{w:" + std::to_string(w) + "}]->(b)");
  };
  const auto before = timing();
  insert(1,2,1);
  insert(2,3,0);
  require(g.value("B", 1, "low") == 7 && g.value("B", 2, "low") == 0,
          "the changed edge must pass the step predicate");
  insert(3,4,1);
  require(g.value("B", 2, "low") == 0, "the prefix must pass the step predicate");
  insert(2,4,1);
  require(g.value("B", 1, "low") == 7 && g.value("B", 2, "low") == 8,
          "an ineligible suffix cannot supply an endpoint value");
  const auto inserted = timing();
  require(inserted.generic_extremum_batches > before.generic_extremum_batches &&
              inserted.source_keys_evaluated == before.source_keys_evaluated,
          "filtered WALK insertions compare local candidates");
  g.run("MATCH(:B{id:2})-[r:R]->(:B{id:3}) SET r.w=1");
  require(g.value("B", 1, "low") == 2 && g.value("B", 2, "low") == 2,
          "enabling an interior edge property refreshes each affected carrier");
  const auto beforeDelete = timing();
  g.run("MATCH(:B{id:2})-[r:R]->(:B{id:4}) DELETE r");
  require(timing().source_keys_evaluated == beforeDelete.source_keys_evaluated,
          "non-extreme filtered deletion stays local");
  g.run("MATCH(:B{id:2})-[r:R]->(:B{id:3}) DELETE r");
  require(g.value("B", 1, "low") == 7 && g.value("B", 2, "low") == 0 &&
              timing().source_keys_evaluated > beforeDelete.source_keys_evaluated,
          "winning filtered deletion refreshes affected extrema");
}

void recursiveInternalNodeExtrema(const std::string& path, const std::string& semantics) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,enabled BOOL,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B,w INT64)",
           "CREATE (:B{id:1,v:9,enabled:false}),(:B{id:2,v:7,enabled:false}),"
           "(:B{id:3,v:2,enabled:false}),(:B{id:4,v:1,enabled:true})",
           "MATCH(a:B{id:1}),(b:B{id:2}) CREATE(a)-[:R{w:1}]->(b)",
           "MATCH(a:B{id:2}),(b:B{id:3}) CREATE(a)-[:R{w:1}]->(b)",
           "MATCH(a:B{id:2}),(b:B{id:4}) CREATE(a)-[:R{w:0}]->(b)"});
  const auto pattern = "-[:R* " + semantics + " 1..2(r,n | WHERE n.enabled = true AND r.w > 0)]->";
  auto read = [&](std::initializer_list<int64_t> expected) {
    g.expect("MATCH(a:B{id:1})" + pattern + "(b:B) RETURN b.id ORDER BY b.id", expected);
  };
  read({2});
  g.run("FILL B(low) FROM (MATCH(a:B)" + pattern + "(b:B) RETURN a.id,min(b.v))");
  require(g.value("B", 1, "low") == 7, "nonmatching terminal remains a valid one-hop endpoint");
  g.run("MATCH(b:B{id:2}) SET b.enabled=true");
  read({2,3});
  require(g.value("B", 1, "low") == 2, "enabling an intermediate node admits the two-hop path");
  g.run("MATCH(b:B{id:2}) SET b.enabled=false");
  read({2});
  require(g.value("B", 1, "low") == 7, "disabling an intermediate node removes the previous winner");
}

void positiveDepthCycleExtrema(const std::string& path, const std::string& semantics) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B,w INT64)",
           "CREATE (:B{id:1,v:3}),(:B{id:2,v:2}),(:B{id:3,v:7}),(:B{id:4,v:9})"});
  const auto match = "MATCH(a:B)-[:R* " + semantics + " 2..2]->(b:B)";
  g.run("FILL B(low) FROM (" + match + " RETURN a.id,min(b.v))");
  const auto timing = [&] { return g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low)"); };
  const auto before = timing();
  g.run("MATCH(a:B{id:2}) CREATE(a)-[:R{w:1}]->(a)");
  require(g.value("B", 2, "low") == 0, "a single loop cannot be used twice");
  g.run("MATCH(a:B{id:2}) CREATE(a)-[:R{w:2}]->(a)");
  require(g.value("B", 2, "low") == (semantics == "TRAIL" ? 2 : 0),
          "a pair of parallel self-loops gives a trail but repeats a vertex");
  g.run("MATCH(a:B{id:1}),(b:B{id:2}) CREATE(a)-[:R{w:3}]->(b)");
  g.run("MATCH(a:B{id:2}),(b:B{id:1}) CREATE(a)-[:R{w:4}]->(b)");
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE(a)-[:R{w:5}]->(b)");
  require(g.value("B", 1, "low") == (semantics == "TRAIL" ? 2 : 7),
          "a legal prefix and suffix may together repeat a forbidden vertex");
  g.run("MATCH(a:B{id:2}),(b:B{id:4}) CREATE(a)-[:R{w:6}]->(b)");
  const auto inserted = timing();
  require(inserted.generic_extremum_batches > before.generic_extremum_batches &&
              inserted.source_keys_evaluated == before.source_keys_evaluated,
          "positive depth cycle-aware insertions compare locally");
  g.run("MATCH(:B{id:2})-[r:R]->(:B{id:4}) DELETE r");
  require(timing().source_keys_evaluated == inserted.source_keys_evaluated,
          "non-extreme cycle-aware deletion stays local");
  g.run("MATCH(:B{id:1})-[r:R]->(:B{id:2}) DELETE r");
  require(g.value("B", 1, "low") == 0 && timing().source_keys_evaluated > inserted.source_keys_evaluated,
          "winning cycle-aware deletion refreshes the source");
  if (semantics == "TRAIL") {
    g.expect("MATCH(a:B{id:2})-[:R* TRAIL 2..2]->(b:B{id:2}) RETURN b.id", {2,2});
    g.run("MATCH(:B{id:2})-[r:R]->(:B{id:2}) WHERE r.w=1 DELETE r");
    require(g.value("B", 2, "low") == 3, "only one physical loop remains");
  }
}

void positiveDepthTypedExtrema(const std::string& path, const std::string& semantics) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B,FROM B TO C,FROM A TO C)",
           "CREATE (:A{id:1}),(:B{id:2}),(:C{id:3,v:7}),(:C{id:4,v:2}),(:C{id:5,v:11})",
           "MATCH(a:A),(c:C{id:4}) CREATE(a)-[:R]->(c)"});
  g.run("FILL A(low) FROM (MATCH(a:A)-[:R* " + semantics +
        " 2..3]->(c:C) RETURN a.id,min(c.v))");
  const auto timing = [&] { return g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)"); };
  const auto before = timing();
  g.run("MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)");
  g.run("MATCH(b:B),(c:C{id:3}) CREATE(b)-[:R]->(c)");
  g.run("MATCH(b:B),(c:C{id:5}) CREATE(b)-[:R]->(c)");
  g.expect("MATCH(a:A)-[:R* " + semantics + " 2..3]->(c:C) RETURN c.v ORDER BY c.v", {7,11});
  g.expect("MATCH(c:C)<-[:R* " + semantics + " 2..3]-(a:A) RETURN c.v ORDER BY c.v", {7,11});
  require(g.value("A", 1, "low") == 7, "positive lower bound excludes the cheaper one-hop endpoint");
  const auto inserted = timing();
  require(inserted.generic_extremum_batches > before.generic_extremum_batches &&
              inserted.source_keys_evaluated == before.source_keys_evaluated,
          "typed acyclic insertions compare extrema locally");
  g.run("MATCH(:B)-[r:R]->(:C{id:5}) DELETE r");
  require(g.value("A", 1, "low") == 7 &&
              timing().source_keys_evaluated == inserted.source_keys_evaluated,
          "non-extreme typed recursive deletion stays local");
  g.run("MATCH(:B)-[r:R]->(:C{id:3}) DELETE r");
  require(g.value("A", 1, "low") == 0 &&
              timing().source_keys_evaluated > inserted.source_keys_evaluated,
          "deleting the winning endpoint refreshes the carrier");
}

void mixedRecursiveBounds(const std::string& path, bool openUpper) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE REL TABLE S(FROM B TO B)",
           "CREATE (:B{id:1,v:20}),(:B{id:2,v:15}),(:B{id:3,v:11}),"
           "(:B{id:4,v:7}),(:B{id:5,v:3})"});
  g.run(std::string("FILL B(low) FROM (MATCH(a:B)-[:R*1..1]->(b:B)-[:S*2..") +
        (openUpper ? "4294967295" : "2") + "]->(c:B) RETURN a.id,min(c.v))");
  const auto timing = [&] { return g.db.getFillIndexRegistry().GetMaintenanceTiming("B(low)"); };
  const auto before = timing();
  g.run("MATCH(a:B{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:S]->(b)");
  require(g.value("B", 1, "low") == 0, "second occurrence needs two hops");
  g.run("MATCH(a:B{id:3}),(b:B{id:4}) CREATE (a)-[:S]->(b)");
  require(g.value("B", 1, "low") == 7, "mixed recursive bounds reach the endpoint");
  g.run("MATCH(a:B{id:4}),(b:B{id:5}) CREATE (a)-[:S]->(b)");
  require(g.value("B", 1, "low") == (openUpper ? 3 : 7), "third hop obeys the upper bound");
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  require(g.value("B", 1, "low") == (openUpper ? 3 : 7) && g.value("B", 2, "low") == 3,
          "first interval excludes a two-hop prefix");
  require(timing().generic_extremum_batches > before.generic_extremum_batches &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "mixed recursive insertions do not requery the source");
  g.run("MATCH(a:B{id:3})-[r:S]->(b:B{id:4}) DELETE r");
  require(g.value("B", 1, "low") == 0 && g.value("B", 2, "low") == 0,
          "removing a shared extreme clears both keys");
}

void boundedRelationshipExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE B(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE K(FROM B TO B,low INT64 DEFAULT 0,high INT64 DEFAULT 0,MANY_ONE)",
           "CREATE REL TABLE R(FROM B TO B)",
           "CREATE (:B{id:1,v:0}),(:B{id:2,v:5}),(:B{id:3,v:3}),(:B{id:4,v:9})",
           "MATCH(a:B{id:1}),(b:B{id:2}) CREATE (a)-[:K]->(b),(a)-[:R]->(b)",
           "FILL K(low,high) FROM (MATCH(a:B)-[:K]->(b:B),(a)-[:R*1..2]->(c:B) "
           "RETURN a.id,b.id,min(c.v),max(c.v))"});
  const auto check = [&](int64_t low, int64_t high) {
    const auto result = g.run("MATCH ()-[k:K]->() RETURN k.low,k.high");
    require(result.length() == 1 &&
                result.response().arrays(0).int64_array().values(0) == low &&
                result.response().arrays(1).int64_array().values(0) == high,
            "bounded relationship MIN/MAX values");
  };
  const auto timing = [&] {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming("K(low,high)");
  };
  check(5, 5);
  const auto before = timing();
  g.run("MATCH(a:B{id:2}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(3, 5);
  g.run("MATCH(a:B{id:3}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  check(3, 5);
  require(timing().generic_extremum_batches > before.generic_extremum_batches &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "bounded relationship extrema insert avoids keyed source");
  g.run("MATCH(a:B{id:2})-[r:R]->(b:B{id:3}) DELETE r");
  check(5, 5);
}

void stringExtrema(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE A(id INT64, smallest STRING DEFAULT '', largest STRING DEFAULT '', PRIMARY KEY(id))",
      "CREATE NODE TABLE B(id INT64, value STRING, PRIMARY KEY(id))",
      "CREATE REL TABLE R(FROM A TO B)",
      "CREATE (:A{id:1}),(:B{id:1,value:'pear'}),(:B{id:2,value:'apple'}),"
      "(:B{id:3,value:'zebra'})",
      "MATCH(a:A{id:1}),(b:B{id:1}) CREATE(a)-[:R]->(b)",
      "MATCH(a:A{id:1}),(b:B{id:2}) CREATE(a)-[:R]->(b)",
      "MATCH(a:A{id:1}),(b:B{id:3}) CREATE(a)-[:R]->(b)",
      "FILL A(smallest) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,min(b.value))",
      "FILL A(largest) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,max(b.value))"});
  const auto check = [&](std::string_view smallest, std::string_view largest) {
    require(g.textValue("A", 1, "smallest") == smallest &&
                g.textValue("A", 1, "largest") == largest,
            "string MIN/MAX maintained value");
  };
  check("apple", "zebra");
  const auto beforeMin = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(smallest)");
  const auto beforeMax = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(largest)");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  check("apple", "zebra");
  const auto afterMin = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(smallest)");
  const auto afterMax = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(largest)");
  require(afterMin.source_keys_evaluated == beforeMin.source_keys_evaluated &&
              afterMax.source_keys_evaluated == beforeMax.source_keys_evaluated,
          "nonextreme string deletion must not run a keyed source query");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  check("zebra", "zebra");
}

void filteredExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low INT64 DEFAULT 0,high INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A{id:1}),(:B{id:1,v:5}),(:B{id:2,v:3}),"
           "(:B{id:3,v:8}),(:B{id:4,v:-9})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "FILL A(low) FROM (MATCH(a:A)-[:R]->(b:B) WHERE b.v > 0 "
           "RETURN a.id,min(b.v))",
           "FILL A(high) FROM (MATCH(a:A)-[:R]->(b:B) WHERE b.v > 0 "
           "RETURN a.id,max(b.v))"});
  auto check = [&](int64_t low, int64_t high) {
    require(g.value("A", 1, "low") == low && g.value("A", 1, "high") == high,
            "filtered MIN/MAX value");
  };
  auto timing = [&](const char* target) {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
  };
  check(5, 5);
  const auto initialLow = timing("A(low)"), initialHigh = timing("A(high)");
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(3, 5);
  g.run("MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  check(3, 8);
  g.run("MATCH(a:A{id:1}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  check(3, 8);
  require(timing("A(low)").source_keys_evaluated == initialLow.source_keys_evaluated &&
              timing("A(high)").source_keys_evaluated == initialHigh.source_keys_evaluated,
          "filtered MIN/MAX insertion must use event candidates");
  require(timing("A(low)").generic_extremum_batches > initialLow.generic_extremum_batches &&
              timing("A(high)").generic_extremum_batches > initialHigh.generic_extremum_batches,
          "filtered MIN/MAX must use generic pattern matcher");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  check(3, 8);
  require(timing("A(low)").source_keys_evaluated == initialLow.source_keys_evaluated &&
              timing("A(high)").source_keys_evaluated == initialHigh.source_keys_evaluated,
          "filtered non-extreme delete must avoid keyed query");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  check(8, 8);
  require(timing("A(low)").source_keys_evaluated > initialLow.source_keys_evaluated,
          "filtered extreme delete must recompute its key");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:3}) DELETE r");
  check(0, 0);
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  check(3, 3);
  const auto beforeImproved = timing("A(low)");
  g.run("MATCH(b:B{id:2}) SET b.v=2");
  check(2, 2);
  require(timing("A(low)").source_keys_evaluated ==
              beforeImproved.source_keys_evaluated,
          "filtered improved minimum property update avoids source query");
  const auto beforeRemoved = timing("A(low)");
  g.run("MATCH(b:B{id:2}) SET b.v=6");
  check(6, 6);
  require(timing("A(low)").source_keys_evaluated >
              beforeRemoved.source_keys_evaluated,
          "filtered removed minimum property update recomputes its key");
  g.run("MATCH(b:B{id:2}) SET b.v=-2");
  check(0, 0);
  const auto beforePredicateInsert = timing("A(low)");
  g.run("MATCH(b:B{id:2}) SET b.v=7");
  check(7, 7);
  require(timing("A(low)").source_keys_evaluated ==
              beforePredicateInsert.source_keys_evaluated,
          "filtered predicate entry uses new candidate");
}

void zeroAndNullExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A{id:1}),(:B{id:1,v:0}),(:B{id:2,v:7}),"
           "(:B{id:3,v:0}),(:B{id:4,v:5})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "FILL A(low) FROM (MATCH(a:A)-[:R]->(b:B) WHERE b.id > 0 "
           "RETURN a.id,min(CASE WHEN b.id = 3 THEN NULL ELSE b.v END))"});
  require(g.value("A", 1, "low") == 0, "zero minimum initial");
  auto timing = [&] {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  };
  const auto before = timing();
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  require(g.value("A", 1, "low") == 0 &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "zero minimum must not trigger an insertion requery");
  g.run("MATCH(b:B{id:2}) SET b.v=8");
  require(g.value("A", 1, "low") == 0 &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "zero minimum must not trigger a non-extreme property requery");
  g.run("MATCH(b:B{id:2}) SET b.v=7");
  require(g.value("A", 1, "low") == 0 &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "zero minimum remains incremental after property restoration");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  require(g.value("A", 1, "low") == 7,
          "zero minimum deletion refresh, got " +
              std::to_string(g.value("A", 1, "low")));
  const auto afterDelete = timing();
  g.run("MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  require(g.value("A", 1, "low") == 7 &&
              timing().source_keys_evaluated == afterDelete.source_keys_evaluated,
          "null minimum candidate must not trigger an insertion requery");
  g.run("MATCH(a:A{id:1}),(b:B{id:4}) CREATE (a)-[:R]->(b)");
  require(g.value("A", 1, "low") == 5 &&
              timing().source_keys_evaluated == afterDelete.source_keys_evaluated,
          "nonnull candidate after null row uses incremental minimum");
}

void filteredRelationshipExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE K(FROM A TO A,low INT64 DEFAULT 0,high INT64 DEFAULT 0,MANY_ONE)",
           "CREATE REL TABLE S(FROM A TO C)",
           "CREATE (:A{id:1}),(:A{id:2}),(:C{id:1,v:5}),(:C{id:2,v:3}),"
           "(:C{id:3,v:8}),(:C{id:4,v:-9})",
           "MATCH(a:A{id:1}),(b:A{id:2}) CREATE (a)-[:K]->(b)",
           "MATCH(a:A{id:1}),(c:C{id:1}) CREATE (a)-[:S]->(c)",
           "FILL K(low) FROM (MATCH(a:A)-[:K]->(b:A),(a)-[:S]->(c:C) "
           "WHERE c.v > 0 RETURN a.id,b.id,min(c.v))",
           "FILL K(high) FROM (MATCH(a:A)-[:K]->(b:A),(a)-[:S]->(c:C) "
           "WHERE c.v > 0 RETURN a.id,b.id,max(c.v))"});
  auto value = [&](const char* property) {
    const auto result = g.run(std::string("MATCH(a:A{id:1})-[k:K]->(b:A{id:2}) RETURN k.") +
                              property);
    require(result.length() == 1, "relationship extreme target edge");
    return result.response().arrays(0).int64_array().values(0);
  };
  auto timing = [&](const char* target) {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
  };
  require(value("low") == 5 && value("high") == 5,
          "relationship extrema initial");
  const auto initialLow = timing("K(low)"), initialHigh = timing("K(high)");
  for (int id : {2, 3, 4})
    g.run("MATCH(a:A{id:1}),(c:C{id:" + std::to_string(id) +
          "}) CREATE (a)-[:S]->(c)");
  require(value("low") == 3 && value("high") == 8,
          "relationship extrema insertion");
  require(timing("K(low)").source_keys_evaluated == initialLow.source_keys_evaluated &&
              timing("K(high)").source_keys_evaluated == initialHigh.source_keys_evaluated &&
              timing("K(low)").generic_extremum_batches > initialLow.generic_extremum_batches,
          "relationship extrema insertion uses generic candidates");
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:1}) DELETE s");
  require(value("low") == 3 && value("high") == 8 &&
              timing("K(low)").source_keys_evaluated == initialLow.source_keys_evaluated,
          "relationship non-extreme deletion avoids source query");
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:2}) DELETE s");
  require(value("low") == 8 && value("high") == 8 &&
              timing("K(low)").source_keys_evaluated > initialLow.source_keys_evaluated,
          "relationship extreme deletion refreshes only its source key");
  const auto beforeProperty = timing("K(low)");
  g.run("MATCH(c:C{id:3}) SET c.v=4");
  require(value("low") == 4 && value("high") == 4 &&
              timing("K(low)").source_keys_evaluated ==
                  beforeProperty.source_keys_evaluated,
          "relationship improved minimum property update avoids source query");
}

void multiOutputRelationshipExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE K(FROM A TO A,low INT64 DEFAULT 0,high INT64 DEFAULT 0,MANY_ONE)",
           "CREATE REL TABLE S(FROM A TO C)",
           "CREATE (:A{id:1}),(:A{id:2}),(:C{id:1,v:5}),"
           "(:C{id:2,v:3}),(:C{id:3,v:8}),(:C{id:4,v:6})",
           "MATCH(a:A{id:1}),(b:A{id:2}) CREATE (a)-[:K]->(b)",
           "MATCH(a:A{id:1}),(c:C{id:1}) CREATE (a)-[:S]->(c)",
           "FILL K(low,high) FROM (MATCH(a:A)-[:K]->(b:A),(a)-[:S]->(c:C) "
           "RETURN a.id,b.id,min(c.v),max(c.v))"});
  const auto value = [&](const char* property) {
    const auto result = g.run(std::string(
        "MATCH(a:A{id:1})-[k:K]->(b:A{id:2}) RETURN k.") + property);
    require(result.length() == 1, "multi-output relationship target edge");
    return result.response().arrays(0).int64_array().values(0);
  };
  const auto check = [&](int64_t low, int64_t high) {
    require(value("low") == low && value("high") == high,
            "multi-output relationship extrema values");
  };
  const auto timing = [&] {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming("K(low,high)");
  };
  check(5, 5);
  const auto before = timing();
  for (const int id : {2, 3, 4})
    g.run("MATCH(a:A{id:1}),(c:C{id:" + std::to_string(id) +
          "}) CREATE (a)-[:S]->(c)");
  check(3, 8);
  const auto inserted = timing();
  require(inserted.source_keys_evaluated == before.source_keys_evaluated &&
              inserted.generic_extremum_batches > before.generic_extremum_batches,
          "multi-output relationship insert avoids keyed source");
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:4}) DELETE s");
  check(3, 8);
  require(timing().source_keys_evaluated == inserted.source_keys_evaluated,
          "multi-output relationship non-extreme delete avoids keyed source");
  g.run("MATCH(c:C{id:1}) SET c.v=7");
  check(3, 8);
  require(timing().source_keys_evaluated == inserted.source_keys_evaluated,
          "multi-output relationship non-extreme property change avoids keyed source");
  g.run("MATCH(c:C{id:1}) SET c.v=5");
  check(3, 8);
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:3}) DELETE s");
  check(3, 5);
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:2}) DELETE s");
  check(5, 5);
}

void zeroRelationshipExtremum(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE K(FROM A TO A,low INT64 DEFAULT 0,MANY_ONE)",
           "CREATE REL TABLE S(FROM A TO C)",
           "CREATE (:A{id:1}),(:A{id:2}),(:C{id:1,v:0}),"
           "(:C{id:2,v:7}),(:C{id:3,v:0})",
           "MATCH(a:A{id:1}),(b:A{id:2}) CREATE (a)-[:K]->(b)",
           "MATCH(a:A{id:1}),(c:C{id:1}) CREATE (a)-[:S]->(c)",
           "FILL K(low) FROM (MATCH(a:A)-[:K]->(b:A),(a)-[:S]->(c:C) "
           "WHERE c.id > 0 RETURN a.id,b.id,"
           "min(CASE WHEN c.id = 3 THEN NULL ELSE c.v END))"});
  auto value = [&] {
    auto result = g.run("MATCH(a:A{id:1})-[k:K]->(b:A{id:2}) RETURN k.low");
    require(result.length() == 1, "zero relationship extremum carrier");
    return result.response().arrays(0).int64_array().values(0);
  };
  auto timing = [&] {
    return g.db.getFillIndexRegistry().GetMaintenanceTiming("K(low)");
  };
  require(value() == 0, "zero relationship minimum initial");
  const auto before = timing();
  g.run("MATCH(a:A{id:1}),(c:C{id:2}) CREATE (a)-[:S]->(c)");
  require(value() == 0 &&
              timing().source_keys_evaluated == before.source_keys_evaluated,
          "zero relationship minimum insertion avoids source query");
  g.run("MATCH(a:A{id:1})-[s:S]->(c:C{id:1}) DELETE s");
  require(value() == 7, "zero relationship minimum deletion refreshes key");
  const auto afterDelete = timing();
  g.run("MATCH(a:A{id:1}),(c:C{id:3}) CREATE (a)-[:S]->(c)");
  require(value() == 7 &&
              timing().source_keys_evaluated == afterDelete.source_keys_evaluated,
          "null relationship candidate avoids source query");
}

void threeHopExtremum(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE D(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE REL TABLE S(FROM B TO C)",
           "CREATE REL TABLE T(FROM C TO D)",
           "CREATE (:A{id:1}),(:B{id:1}),(:C{id:1}),(:D{id:1,v:5}),"
           "(:D{id:2,v:3}),(:D{id:3,v:8})",
           "MATCH(a:A{id:1}),(b:B{id:1}),(c:C{id:1}),(d:D{id:1}) "
           "CREATE (a)-[:R]->(b)-[:S]->(c)-[:T]->(d)",
           "FILL A(low) FROM (MATCH(a:A)-[:R]->(b:B)-[:S]->(c:C)-[:T]->(d:D) "
           "WHERE d.v > 0 RETURN a.id,min(d.v))"});
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(c:C{id:1}),(d:D{id:2}) CREATE (c)-[:T]->(d)");
  require(g.value("A", 1, "low") == 3,
          "three-hop minimum insertion");
  const auto inserted = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  require(inserted.source_keys_evaluated == before.source_keys_evaluated &&
              inserted.generic_extremum_batches > before.generic_extremum_batches,
          "three-hop minimum uses generic event candidates");
  g.run("MATCH(c:C{id:1}),(d:D{id:3}) CREATE (c)-[:T]->(d)");
  const auto beforeNonExtreme = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(c:C{id:1})-[t:T]->(d:D{id:3}) DELETE t");
  require(g.value("A", 1, "low") == 3 &&
              g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)")
                  .source_keys_evaluated == beforeNonExtreme.source_keys_evaluated,
          "three-hop non-extreme deletion avoids source query");
  g.run("MATCH(c:C{id:1})-[t:T]->(d:D{id:2}) DELETE t");
  require(g.value("A", 1, "low") == 5,
          "three-hop extreme deletion refreshes key");
}
void edgeExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,minimum INT64 DEFAULT 0,maximum INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B,w INT64)",
           "CREATE (:A{id:1}),(:B{id:1}),(:B{id:2}),(:B{id:3})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R{w:5}]->(b)",
           "FILL A(minimum) FROM (MATCH(a:A)-[r:R]->(b:B) RETURN a.id,min(r.w))",
           "FILL A(maximum) FROM (MATCH(a:A)-[r:R]->(b:B) RETURN a.id,max(r.w))"});
  auto check = [&](int64_t minimum, int64_t maximum) {
    require(g.value("A", 1, "minimum") == minimum &&
                g.value("A", 1, "maximum") == maximum,
            "edge MIN/MAX maintained values");
  };
  check(5, 5);
  const auto minBefore = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  const auto maxBefore = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)");
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R{w:3}]->(b)");
  g.run("MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:R{w:8}]->(b)");
  check(3, 8);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)").source_keys_evaluated ==
              minBefore.source_keys_evaluated &&
              g.db.getFillIndexRegistry().GetMaintenanceTiming("A(maximum)").source_keys_evaluated ==
              maxBefore.source_keys_evaluated,
          "edge MIN/MAX insert must compare without a source query");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  check(3, 8);
  const auto minBeforeChange = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:3}) SET r.w=2");
  check(2, 3);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)").source_keys_evaluated ==
              minBeforeChange.source_keys_evaluated,
          "edge MIN property improvement must compare without a source query");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  check(2, 2);
  inc_test::DirectMutator mutator(g.db);
  auto& writer = mutator.interface();
  const auto a = writer.schema().get_vertex_label_id("A");
  const auto b = writer.schema().get_vertex_label_id("B");
  const auto r = writer.schema().get_edge_label_id("R");
  auto vertex = [&](neug::label_t label, int64_t id) {
    neug::vid_t value;
    require(writer.GetVertexIndex(label, neug::Property::from_int64(id), value),
            "edge MIN/MAX batch vertex");
    return value;
  };
  const auto a1 = vertex(a, 1), b1 = vertex(b, 1),
             b2 = vertex(b, 2), b3 = vertex(b, 3);
  const auto beforeBatch = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)");
  require(writer.BatchAddEdges(a, b, r,
          {{a1, b1, {neug::Property::from_int64(5)}},
           {a1, b2, {neug::Property::from_int64(3)}}}).ok(),
          "edge MIN/MAX batch insert");
  check(2, 5);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(minimum)").source_keys_evaluated ==
              beforeBatch.source_keys_evaluated,
          "edge MIN/MAX batch insert must compare without a source query");
  require(writer.BatchDeleteEdges(a, b, r, {{a1, b1}, {a1, b2}}).ok(),
          "edge MIN/MAX batch delete");
  check(2, 2);
  std::vector<neug::EdgeUpdateGroup> mixed{
      {a, b, r, {{a1, b3}}, {{a1, b1, {neug::Property::from_int64(5)}}}}};
  require(writer.BatchApplyEdgeUpdates(mixed).ok(),
          "edge MIN/MAX mixed batch");
  check(5, 5);
}

void twoHopEdgeExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,mn INT64 DEFAULT 0,mx INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE REL TABLE S(FROM B TO C,w INT64)",
           "CREATE (:A{id:1}),(:A{id:2}),(:B{id:1}),(:C{id:1}),(:C{id:2}),(:C{id:3})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "MATCH(b:B{id:1}),(c:C{id:1}) CREATE (b)-[:S{w:5}]->(c)",
           "FILL A(mn) FROM (MATCH(a:A)-[:R]->(b:B)-[s:S]->(c:C) RETURN a.id,min(s.w))",
           "FILL A(mx) FROM (MATCH(a:A)-[:R]->(b:B)-[s:S]->(c:C) RETURN a.id,max(s.w))"});
  auto check = [&](int64_t mn, int64_t mx) {
    require(g.value("A", 1, "mn") == mn && g.value("A", 1, "mx") == mx,
            "two-hop edge extrema values");
  };
  check(5, 5);
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mn)");
  const auto beforeMax = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mx)");
  g.run("MATCH(b:B{id:1}),(c:C{id:2}) CREATE (b)-[:S{w:3}]->(c)");
  g.run("MATCH(b:B{id:1}),(c:C{id:3}) CREATE (b)-[:S{w:8}]->(c)");
  check(3, 8);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mn)")
              .source_keys_evaluated == before.source_keys_evaluated &&
              g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mx)")
                  .source_keys_evaluated == beforeMax.source_keys_evaluated,
          "two-hop edge MIN/MAX insert compares without source query");
  const auto beforeFirstHop = g.db.getFillIndexRegistry()
                                  .GetMaintenanceTiming("A(mn)");
  g.run("MATCH(a:A{id:2}),(b:B{id:1}) CREATE (a)-[:R]->(b)");
  require(g.value("A", 2, "mn") == 3 && g.value("A", 2, "mx") == 8,
          "two-hop edge first-hop insertion");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mn)")
              .source_keys_evaluated == beforeFirstHop.source_keys_evaluated,
          "two-hop edge first-hop insertion compares without source query");
  const auto beforeImprovement = g.db.getFillIndexRegistry()
                                     .GetMaintenanceTiming("A(mn)");
  g.run("MATCH(b:B{id:1})-[s:S]->(c:C{id:3}) SET s.w=2");
  check(2, 5);
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(mn)")
              .source_keys_evaluated == beforeImprovement.source_keys_evaluated,
          "two-hop edge property improvement compares without source query");
  g.run("MATCH(b:B{id:1})-[s:S]->(c:C{id:2}) DELETE s");
  check(2, 5);
  inc_test::DirectMutator mutator(g.db);
  auto& writer = mutator.interface();
  const auto b = writer.schema().get_vertex_label_id("B");
  const auto c = writer.schema().get_vertex_label_id("C");
  const auto s = writer.schema().get_edge_label_id("S");
  neug::vid_t b1, c2, c3;
  require(writer.GetVertexIndex(b, neug::Property::from_int64(1), b1) &&
              writer.GetVertexIndex(c, neug::Property::from_int64(2), c2) &&
              writer.GetVertexIndex(c, neug::Property::from_int64(3), c3),
          "two-hop edge mixed vertices");
  std::vector<neug::EdgeUpdateGroup> mixed{
      {b, c, s, {{b1, c3}},
       {{b1, c2, {neug::Property::from_int64(4)}}}}};
  require(writer.BatchApplyEdgeUpdates(mixed).ok(),
          "two-hop edge mixed delete and insert");
  check(4, 5);
  require(g.value("A", 2, "mn") == 4 && g.value("A", 2, "mx") == 5,
          "two-hop edge mixed second anchor");
}
void doubleExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low DOUBLE DEFAULT 0.0,high DOUBLE DEFAULT 0.0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v DOUBLE,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A{id:1}),(:B{id:1,v:5.5}),(:B{id:2,v:3.25}),(:B{id:3,v:8.75})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "FILL A(low) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,min(b.v))",
           "FILL A(high) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,max(b.v))"});
  auto value = [&](const std::string& name) {
    const auto label = g.db.schema().get_vertex_label_id("A");
    neug::vid_t vertex;
    require(g.db.graph().get_lid(label, neug::Property::from_int64(1), vertex, 0),
            "DOUBLE extremum anchor");
    const auto property = g.db.schema().get_vertex_schema(label)->get_property_index(name);
    return g.db.graph().GetVertexPropertyColumn(label, property)->get_prop(vertex).as_double();
  };
  require(value("low") == 5.5 && value("high") == 5.5, "DOUBLE initial extrema");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  require(value("low") == 3.25 && value("high") == 5.5, "DOUBLE insert minimum");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              before.source_keys_evaluated,
          "DOUBLE insert must not recompute source");
  g.run("MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:R]->(b)");
  require(value("high") == 8.75, "DOUBLE insert maximum");
  const auto beforeProperty = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(b:B{id:1}) SET b.v=6.5");
  require(value("low") == 3.25 && value("high") == 8.75,
          "DOUBLE non-extreme property update");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              beforeProperty.source_keys_evaluated,
          "DOUBLE non-extreme property update must not query source");
  g.run("MATCH(b:B{id:1}) SET b.v=5.5");
  const auto beforeImprovement = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(b:B{id:1}) SET b.v=2.5");
  require(value("low") == 2.5, "DOUBLE property update improves minimum");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              beforeImprovement.source_keys_evaluated,
          "DOUBLE improved minimum must not query source");
  g.run("MATCH(b:B{id:1}) SET b.v=5.5");
  require(value("low") == 3.25, "DOUBLE removed minimum recomputed locally");
  const auto beforeDelete = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:1}) DELETE r");
  require(value("low") == 3.25 && value("high") == 8.75,
          "DOUBLE non-extreme deletion");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              beforeDelete.source_keys_evaluated,
          "DOUBLE non-extreme delete must not recompute source");
  g.run("MATCH(a:A{id:1})-[r:R]->(b:B{id:2}) DELETE r");
  require(value("low") == 8.75, "DOUBLE extreme deletion");
}

void mixedEdgeDelta(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,m INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B,MANY_ONE)",
           "CREATE REL TABLE S(FROM B TO C,MANY_ONE)",
           "CREATE (:A{id:1}),(:B{id:1}),(:B{id:2}),(:C{id:1,v:7})",
           "MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)",
           "MATCH(b:B{id:1}),(c:C{id:1}) CREATE (b)-[:S]->(c)",
           "FILL A(c) FROM (MATCH(a:A)-[:R]->(b:B)-[:S]->(c:C) RETURN a.id,count(c))",
           "FILL A(m) FROM (MATCH(a:A)-[:R]->(b:B)-[:S]->(c:C) RETURN a.id,min(c.v))"});
  require(g.value("A", 1, "c") == 1, "mixed delta initial COUNT");
  require(g.value("A", 1, "m") == 7, "mixed delta initial MIN");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(m)");
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::EmbeddedVersionManager versions;
  auto global = std::make_shared<neug::execution::GlobalQueryCache>(nullptr);
  neug::execution::LocalQueryCache cache(global);
  neug::LocalWalWriter writer(path + "/mixed-wal", 0);
  writer.open();
  auto& schema = g.db.schema();
  const auto a = schema.get_vertex_label_id("A");
  const auto b = schema.get_vertex_label_id("B");
  const auto c = schema.get_vertex_label_id("C");
  const auto r = schema.get_edge_label_id("R");
  const auto s = schema.get_edge_label_id("S");
  {
    neug::UpdateTransaction txn(g.db.graph(), allocator, writer, versions,
                                cache, 1, &g.db.getFillIndexRegistry());
    auto vertex = [&](neug::label_t label, int64_t id) {
      neug::vid_t value;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(id), value),
              "mixed delta vertex");
      return value;
    };
    const auto a1 = vertex(a, 1), b1 = vertex(b, 1), b2 = vertex(b, 2), c1 = vertex(c, 1);
    std::vector<neug::UpdateTransaction::EdgeUpdateGroup> groups{
        {a, b, r, {{a1, b1}}, {{a1, b2, {}}}},
        {b, c, s, {{b1, c1}}, {{b2, c1, {}}}}};
    neug::StorageTPUpdateInterface tp(txn);
    neug::StorageUpdateInterface& writerInterface = tp;
    require(writerInterface.BatchApplyEdgeUpdates(groups).ok(),
            "mixed TP edge delta through update interface");
    require(g.value("A", 1, "c") == 1, "mixed delta refreshed COUNT");
    require(g.value("A", 1, "m") == 7, "mixed delta refreshed MIN");
    const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(m)");
    require(after.source_refreshes == before.source_refreshes + 1 &&
                after.source_full_refreshes == before.source_full_refreshes,
            "mixed delta refreshes source once after both phases");
    require(txn.Commit(), "mixed delta commit");
  }
  writer.close();
  require(g.value("A", 1, "c") == 1, "mixed delta committed COUNT");
  require(g.value("A", 1, "m") == 7, "mixed delta committed MIN");
  neug::StorageAPUpdateInterface ap(g.db.graph(), 1, allocator,
                                    &g.db.getFillIndexRegistry());
  auto vertex = [&](neug::label_t label, int64_t id) {
    neug::vid_t value;
    require(ap.GetVertexIndex(label, neug::Property::from_int64(id), value),
            "mixed AP delta vertex");
    return value;
  };
  const auto a1 = vertex(a, 1), b1 = vertex(b, 1), b2 = vertex(b, 2);
  const auto c1 = vertex(c, 1);
  const auto beforeAp = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(m)");
  std::vector<neug::EdgeUpdateGroup> reverse{
      {a, b, r, {{a1, b2}}, {{a1, b1, {}}}},
      {b, c, s, {{b2, c1}}, {{b1, c1, {}}}}};
  neug::StorageUpdateInterface& writerInterface = ap;
  require(writerInterface.BatchApplyEdgeUpdates(reverse).ok(),
          "mixed AP edge delta through update interface");
  require(g.value("A", 1, "c") == 1 && g.value("A", 1, "m") == 7,
          "mixed AP delta refreshed both targets");
  const auto afterAp = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(m)");
  require(afterAp.source_refreshes == beforeAp.source_refreshes + 1 &&
              afterAp.source_full_refreshes == beforeAp.source_full_refreshes,
          "mixed AP delta uses one keyed source refresh");
}

void twoHopExtrema(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,low INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64,v INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE REL TABLE S(FROM B TO C)",
           "CREATE (:A{id:1}),(:B{id:1}),(:C{id:1,v:7}),(:C{id:2,v:5})",
           "MATCH(a:A{id:1}),(b:B{id:1}),(c:C{id:1}) "
           "CREATE (a)-[:R]->(b)-[:S]->(c)",
           "FILL A(low) FROM (MATCH(a:A)-[:R]->(b:B)-[:S]->(c:C) "
           "RETURN a.id,min(c.v))"});
  require(g.value("A", 1, "low") == 7, "two-hop minimum initial");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(b:B{id:1}),(c:C{id:2}) CREATE (b)-[:S]->(c)");
  require(g.value("A", 1, "low") == 5, "two-hop minimum insertion");
  const auto inserted = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  require(inserted.source_keys_evaluated == before.source_keys_evaluated,
          "two-hop minimum insertion must not query source");
  g.run("MATCH(b:B{id:1})-[e:S]->(c:C{id:2}) DELETE e");
  require(g.value("A", 1, "low") == 7, "two-hop minimum deletion");
  const auto deleted = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  require(deleted.source_full_refreshes == before.source_full_refreshes,
          "two-hop minimum deletion must remain keyed");
  g.run("MATCH(c:C{id:1}) SET c.v=6");
  require(g.value("A", 1, "low") == 6, "two-hop minimum property update");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              deleted.source_keys_evaluated,
          "two-hop improved minimum must not query source");
  g.run("CREATE (:B{id:2})");
  g.run("MATCH(b:B{id:2}),(c:C{id:2}) CREATE (b)-[:S]->(c)");
  const auto beforeFirstHop = g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)");
  g.run("MATCH(a:A{id:1}),(b:B{id:2}) CREATE (a)-[:R]->(b)");
  require(g.value("A", 1, "low") == 5, "two-hop first-hop insertion");
  require(g.db.getFillIndexRegistry().GetMaintenanceTiming("A(low)").source_keys_evaluated ==
              beforeFirstHop.source_keys_evaluated,
          "two-hop first-hop insertion must not query source");
  g.run("MATCH(a:A{id:1})-[e:R]->(b:B{id:2}) DELETE e");
  require(g.value("A", 1, "low") == 6, "two-hop first-hop deletion");
}

void mixedReplyTreeKeys(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY,c INT64 DEFAULT 0)",
      "CREATE NODE TABLE POST(id INT64 PRIMARY KEY,language STRING,content STRING,length INT64,creationDate TIMESTAMP)",
      "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY,content STRING,length INT64,creationDate TIMESTAMP)",
      "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
      "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
      "CREATE (:PERSON{id:1}),(:PERSON{id:2}),"
      "(:POST{id:10,language:'en',content:'root',length:5,creationDate:TIMESTAMP('2012-01-01')}),"
      "(:POST{id:11,language:'en',content:'root',length:5,creationDate:TIMESTAMP('2012-01-01')}),"
      "(:COMMENT{id:20,content:'x',length:5,creationDate:TIMESTAMP('2012-01-01')})",
      "MATCH (m:COMMENT{id:20}),(p:PERSON{id:1}),(root:POST{id:10}) "
      "CREATE (m)-[:HASCREATOR]->(p),(m)-[:REPLYOF]->(root)",
      "FILL PERSON(c) FROM (MATCH (person:PERSON)<-[:HASCREATOR]-(message:COMMENT:POST)"
      "-[:REPLYOF*0..]->(post:POST) WHERE message.content IS NOT NULL AND "
      "message.length < 10 AND message.creationDate > TIMESTAMP('2000-01-01') "
      "AND post.language IN CAST(['en'] AS STRING[]) RETURN person.id, count(message))"});
  require(g.value("PERSON", 1, "c") == 1, "mixed reply initial count");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("PERSON(c)");
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::EmbeddedTransaction embedded(g.db.graph(), allocator, nullptr,
                                     &g.db.getFillIndexRegistry());
  auto& txn = embedded.transaction;
  const auto& schema = g.db.schema();
  const auto comment = schema.get_vertex_label_id("COMMENT");
  const auto post = schema.get_vertex_label_id("POST");
  const auto person = schema.get_vertex_label_id("PERSON");
  auto vertex = [&](neug::label_t label, int64_t id) {
    neug::vid_t value;
    require(txn.GetVertexIndex(label, neug::Property::from_int64(id), value),
            "mixed reply endpoint");
    return value;
  };
  const auto c20 = vertex(comment, 20), p10 = vertex(post, 10);
  const auto p11 = vertex(post, 11), u1 = vertex(person, 1), u2 = vertex(person, 2);
  std::vector<neug::EdgeUpdateGroup> changes{
      {comment, post, schema.get_edge_label_id("REPLYOF"),
       {{c20, p10}}, {{c20, p11, {}}}},
      {comment, person, schema.get_edge_label_id("HASCREATOR"),
       {{c20, u1}}, {{c20, u2, {}}}}};
  require(txn.BatchApplyEdgeUpdates(changes).ok(), "mixed reply tree delta");
  require(txn.Commit(), "mixed reply tree commit");
  require(g.value("PERSON", 1, "c") == 0 && g.value("PERSON", 2, "c") == 1,
          "mixed reply tree result");
  const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("PERSON(c)");
  require(after.source_full_refreshes == before.source_full_refreshes,
          "mixed reply tree must refresh affected persons only");
}

void renamedThreeHopCount(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE D(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE REL TABLE S(FROM B TO C)",
           "CREATE REL TABLE T(FROM C TO D)",
           "CREATE REL TABLE X(FROM A TO D,n INT64)",
           "CREATE (:A{id:1}),(:B{id:1}),(:C{id:1}),(:D{id:1})",
           "MATCH(a:A{id:1}),(b:B{id:1}),(c:C{id:1}),(d:D{id:1}) "
           "CREATE (a)-[:R]->(b)-[:S]->(c)-[:T]->(d)",
           "FILL X() FROM (MATCH(a:A)-[:R]->(b:B)-[:S]->(c:C)-[:T]->(d:D) "
           "RETURN a.id,d.id,count(*))"});
  g.expect("MATCH(a:A)-[x:X]->(d:D) RETURN x.n", {1});
  g.run("MATCH(a:A)-[r:R]->(b:B) DELETE r");
  g.expect("MATCH(a:A)-[x:X]->(d:D) RETURN x.n", {});
  g.run("MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)");
  g.expect("MATCH(a:A)-[x:X]->(d:D) RETURN x.n", {1});
  g.run("MATCH(b:B)-[s:S]->(c:C) DELETE s");
  g.expect("MATCH(a:A)-[x:X]->(d:D) RETURN x.n", {});
  g.run("MATCH(b:B{id:1}),(c:C{id:1}) CREATE (b)-[:S]->(c)");
  g.expect("MATCH(a:A)-[x:X]->(d:D) RETURN x.n", {1});
}

void renamedTwoHopDerived(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE REL TABLE S(FROM B TO C)",
           "CREATE REL TABLE X(FROM A TO C)",
           "CREATE (:A{id:1}),(:B{id:1}),(:B{id:2}),(:C{id:1})",
           "MATCH(a:A{id:1}),(b:B) CREATE (a)-[:R]->(b)",
           "MATCH(b:B),(c:C{id:1}) CREATE (b)-[:S]->(c)",
           "FILL X() FROM (MATCH(a:A)-[:R]->(m:B)-[:S]->(c:C) RETURN a.id,c.id)"});
  auto count = [&] { return g.run("MATCH(a:A)-[:X]->(c:C) RETURN a.id").length(); };
  require(count() == 2, "renamed two-hop initial bag");
  g.run("MATCH(a:A)-[r:R]->(b:B{id:1}) DELETE r");
  require(count() == 1, "renamed two-hop first delete");
  g.run("MATCH(a:A{id:1}),(b:B{id:1}) CREATE (a)-[:R]->(b)");
  require(count() == 2, "renamed two-hop first insert");
  g.run("MATCH(b:B{id:2})-[s:S]->(c:C) DELETE s");
  require(count() == 1, "renamed two-hop second delete");
  g.run("MATCH(b:B{id:2}),(c:C{id:1}) CREATE (b)-[:S]->(c)");
  require(count() == 2, "renamed two-hop second insert");
}

void renamedRootEntryLookup(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE T(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE R(FROM A TO A,MANY_ONE)",
           "CREATE REL TABLE S(FROM A TO T,MANY_ONE)",
           "CREATE REL TABLE ROOT(FROM A TO T)",
           "CREATE (:A{id:1}),(:A{id:2}),(:A{id:3}),(:A{id:4}),(:T{id:1})",
           "MATCH(a:A{id:1}),(t:T{id:1}) CREATE (a)-[:S]->(t)",
           "MATCH(a:A{id:2}),(p:A{id:1}) CREATE (a)-[:R]->(p)",
           "MATCH(a:A{id:3}),(p:A{id:2}) CREATE (a)-[:R]->(p)",
           "FILL ROOT() FROM (MATCH (a:A)-[:R*0..]->(p:A)-[:S]->(t:T) "
           "RETURN a.id,t.id)"});
  auto rooted = [&](int64_t id) {
    return g.run("MATCH (a:A{id:" + std::to_string(id) +
                 "})-[:ROOT]->(:T{id:1}) RETURN a.id").length() == 1;
  };
  require(rooted(3) && !rooted(4), "renamed root entry initial");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("ROOT()");
  g.run("MATCH (a:A{id:4}),(p:A{id:3}) CREATE (a)-[:R]->(p)");
  require(rooted(4), "renamed root entry regular edge insertion");
  const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("ROOT()");
  require(after.unique_walk_batches > before.unique_walk_batches &&
              after.source_full_refreshes == before.source_full_refreshes,
          "renamed root lookup reads stored parent entry");
}

void recursiveForestParentEntry(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE P(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE R(FROM C TO C, FROM C TO P)",
           "CREATE REL TABLE ROOT(FROM C TO P, FROM P TO P, MANY_ONE)",
           "CREATE (:C{id:1}),(:C{id:2}),(:C{id:3}),(:C{id:4}),(:C{id:5}),(:P{id:1})",
           "MATCH(c:C{id:1}),(p:P{id:1}) CREATE (c)-[:R]->(p)",
           "MATCH(c:C{id:2}),(p:C{id:1}) CREATE (c)-[:R]->(p)",
           "MATCH(c:C{id:3}),(p:C{id:2}) CREATE (c)-[:R]->(p)",
           "MATCH(c:C{id:4}),(p:C{id:3}) CREATE (c)-[:R]->(p)",
           "FILL ROOT() FROM (MATCH (p:P)<-[:R*0..4294967295]-(c:C:P) "
           "RETURN DISTINCT c.id,p.id)"});
  auto rooted = [&](int64_t id) {
    return g.run("MATCH (c:C{id:" + std::to_string(id) +
                 "})-[:ROOT]->(:P{id:1}) RETURN c.id").length() == 1;
  };
  require(rooted(4) && !rooted(5), "recursive forest initial");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming("ROOT()");
  g.run("MATCH (c:C{id:5}),(p:C{id:4}) CREATE (c)-[:R]->(p)");
  require(rooted(5), "recursive forest regular edge insertion");
  const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming("ROOT()");
  require(after.forest_root_entry_reads > before.forest_root_entry_reads &&
              after.forest_root_base_reads - before.forest_root_base_reads <= 4 &&
              after.source_full_refreshes == before.source_full_refreshes,
          "recursive forest reads parent root entry");
}

void renamedBranchedCount(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE F(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE P(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE U(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE E(FROM F TO P)",
           "CREATE REL TABLE ROOT(FROM C TO P, FROM P TO P)",
           "CREATE REL TABLE AUTHOR(FROM C TO U, FROM P TO U)",
           "CREATE REL TABLE Y(FROM F TO U,n INT64)",
           "CREATE (:F{id:1}),(:P{id:1}),(:C{id:1}),(:U{id:1})",
           "MATCH(f:F{id:1}),(p:P{id:1}) CREATE (f)-[:E]->(p)",
           "MATCH(c:C{id:1}),(p:P{id:1}) CREATE (c)-[:ROOT]->(p)",
           "MATCH(p:P{id:1}) CREATE (p)-[:ROOT]->(p)",
           "MATCH(c:C{id:1}),(u:U{id:1}) CREATE (c)-[:AUTHOR]->(u)",
           "MATCH(p:P{id:1}),(u:U{id:1}) CREATE (p)-[:AUTHOR]->(u)",
           "FILL Y() FROM (MATCH(f:F)-[:E]->(p:P)<-[:ROOT]-(m:C:P)-[:AUTHOR]->(u:U) "
           "RETURN f.id,u.id,count(*))"});
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {2});
  g.run("MATCH(f:F)-[e:E]->(p:P) DELETE e");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {});
  g.run("MATCH(f:F{id:1}),(p:P{id:1}) CREATE (f)-[:E]->(p)");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {2});
  g.run("MATCH(c:C)-[r:ROOT]->(p:P) DELETE r");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {1});
  g.run("MATCH(c:C{id:1}),(p:P{id:1}) CREATE (c)-[:ROOT]->(p)");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {2});
  g.run("MATCH(p:P)-[a:AUTHOR]->(u:U) DELETE a");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {1});
  g.run("MATCH(p:P{id:1}),(u:U{id:1}) CREATE (p)-[:AUTHOR]->(u)");
  g.expect("MATCH(f:F)-[y:Y]->(u:U) RETURN y.n", {2});
}

void mixedStudyPair(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE ORGANISATION(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
           "CREATE REL TABLE STUDYAT(FROM PERSON TO ORGANISATION,classYear INT64)",
           "CREATE (:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3}),(:ORGANISATION{id:1})",
           "MATCH(a:PERSON{id:1}),(b:PERSON{id:2}) CREATE (a)-[:KNOWS]->(b)",
           "MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:1}) CREATE (p)-[:STUDYAT{classYear:2000}]->(u)",
           "MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:1}) CREATE (p)-[:STUDYAT{classYear:2001}]->(u)",
           "ALTER TABLE KNOWS ADD bi20StudyPairCount INT64 DEFAULT 0",
           "ALTER TABLE KNOWS ADD bi20MinYearGap DOUBLE DEFAULT 0.0",
           "FILL KNOWS(bi20StudyPairCount,bi20MinYearGap) FROM ("
           "MATCH(personA:PERSON)-[:KNOWS]->(personB:PERSON) WITH personA,personB "
           "MATCH(personA)-[a:STUDYAT]->(university:ORGANISATION)<-[b:STUDYAT]-(personB) "
           "RETURN personA.id,personB.id,count(a),min(CASE WHEN cast(a.classYear,'DOUBLE') >= "
           "cast(b.classYear,'DOUBLE') THEN cast(a.classYear,'DOUBLE') - "
           "cast(b.classYear,'DOUBLE') ELSE cast(b.classYear,'DOUBLE') - "
           "cast(a.classYear,'DOUBLE') END))"});
  const std::string target = "KNOWS(bi20StudyPairCount,bi20MinYearGap)";
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::EmbeddedVersionManager versions;
  auto global = std::make_shared<neug::execution::GlobalQueryCache>(nullptr);
  neug::execution::LocalQueryCache cache(global);
  neug::LocalWalWriter writer(path + "/mixed-wal", 0);
  writer.open();
  auto& schema = g.db.schema();
  const auto person = schema.get_vertex_label_id("PERSON");
  const auto organisation = schema.get_vertex_label_id("ORGANISATION");
  const auto knows = schema.get_edge_label_id("KNOWS");
  const auto study = schema.get_edge_label_id("STUDYAT");
  {
    neug::UpdateTransaction txn(g.db.graph(), allocator, writer, versions,
                                cache, 1, &g.db.getFillIndexRegistry());
    auto vertex = [&](neug::label_t label, int64_t id) {
      neug::vid_t value;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(id), value),
              "study pair vertex");
      return value;
    };
    const auto one = vertex(person, 1), three = vertex(person, 3);
    const auto university = vertex(organisation, 1);
    std::vector<neug::Property> defaults;
    for (auto type : schema.get_edge_properties_id(person, person, knows))
      defaults.push_back(neug::get_default_value(type));
    std::vector<neug::UpdateTransaction::EdgeUpdateGroup> groups{
        {person, person, knows, {}, {{one, three, defaults}}},
        {person, organisation, study, {},
         {{three, university, {neug::Property::from_int64(2002)}}}}};
    require(txn.BatchApplyEdgeUpdates(groups).ok(), "mixed study pair insert");
    const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
    require(after.source_full_refreshes == before.source_full_refreshes &&
                after.source_refreshes == before.source_refreshes + 1,
            "mixed study pair uses one keyed source refresh");
    require(txn.Commit(), "mixed study pair commit");
  }
  writer.close();
  neug::vid_t one, three;
  require(g.db.graph().get_lid(person, neug::Property::from_int64(1), one, 1) &&
              g.db.graph().get_lid(person, neug::Property::from_int64(3), three, 1),
          "study pair committed vertices");
  const auto outgoing = g.db.graph().GetGenericOutgoingGraphView(
      person, person, knows, 1).get_edges(one);
  const auto counts = g.db.graph().GetEdgeDataAccessor(
      person, person, knows, "bi20StudyPairCount");
  const auto gaps = g.db.graph().GetEdgeDataAccessor(
      person, person, knows, "bi20MinYearGap");
  bool found = false;
  for (auto it = outgoing.begin(); it != outgoing.end(); ++it)
    if (it.get_vertex() == three) {
      require(counts.get_data(it).as_int64() == 1 &&
                  gaps.get_data(it).as_double() == 2.0,
              "mixed study pair materialized statistics");
      found = true;
    }
  require(found, "mixed study pair physical carrier");
  const auto beforeSelf = g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
  neug::LocalWalWriter selfWriter(path + "/self-wal", 0);
  selfWriter.open();
  {
    neug::UpdateTransaction txn(g.db.graph(), allocator, selfWriter, versions,
                                cache, 2, &g.db.getFillIndexRegistry());
    std::vector<neug::Property> defaults;
    for (auto type : schema.get_edge_properties_id(person, person, knows))
      defaults.push_back(neug::get_default_value(type));
    require(txn.BatchAddEdges(person, person, knows,
                              std::vector<std::tuple<neug::vid_t, neug::vid_t,
                                                     std::vector<neug::Property>>>{
                                  {one, one, defaults}}).ok(),
            "self study pair insert");
    require(txn.Commit(), "self study pair commit");
  }
  selfWriter.close();
  const auto afterSelf = g.db.getFillIndexRegistry().GetMaintenanceTiming(target);
  require(afterSelf.source_full_refreshes == beforeSelf.source_full_refreshes,
          "self pair fallback must remain keyed");
}

void renamedStudyPair(const std::string& path) {
  Graph g(path);
  g.setup({
      "CREATE NODE TABLE U(id INT64 PRIMARY KEY)",
      "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
      "CREATE REL TABLE LINK(FROM U TO U)",
      "CREATE REL TABLE ATTENDS(FROM U TO C,yr INT64)",
      "CREATE (:U{id:1}),(:U{id:2}),(:C{id:10}),(:C{id:20}),(:C{id:30})",
      "MATCH(x:U{id:1}),(y:U{id:2}) CREATE (x)-[:LINK]->(y)",
      "MATCH(x:U{id:1}),(c:C{id:10}) CREATE (x)-[:ATTENDS{yr:2000}]->(c)",
      "MATCH(y:U{id:2}),(c:C{id:10}) CREATE (y)-[:ATTENDS{yr:2001}]->(c)",
      "ALTER TABLE LINK ADD pairCount INT64 DEFAULT 0",
      "ALTER TABLE LINK ADD minGap DOUBLE DEFAULT 0.0",
      "FILL LINK(pairCount,minGap) FROM ("
      "MATCH(x:U)-[:LINK]->(y:U) WITH x,y "
      "MATCH(x)-[first:ATTENDS]->(campus:C)<-[second:ATTENDS]-(y) "
      "RETURN x.id,y.id,count(first),"
      "min(CASE WHEN cast(first.yr,'DOUBLE')>=cast(second.yr,'DOUBLE') "
      "THEN cast(first.yr,'DOUBLE')-cast(second.yr,'DOUBLE') "
      "ELSE cast(second.yr,'DOUBLE')-cast(first.yr,'DOUBLE') END))"});
  auto values = [&](neug::timestamp_t ts) {
    const auto u = g.db.schema().get_vertex_label_id("U");
    const auto link = g.db.schema().get_edge_label_id("LINK");
    neug::vid_t one;
    require(g.db.graph().get_lid(u, neug::Property::from_int64(1), one, ts),
            "renamed shared-neighbor source");
    const auto edges = g.db.graph().GetGenericOutgoingGraphView(u, u, link, ts)
                           .get_edges(one);
    auto it = edges.begin();
    require(it != edges.end(), "renamed shared-neighbor carrier");
    const auto counts = g.db.graph().GetEdgeDataAccessor(u, u, link, "pairCount");
    const auto gaps = g.db.graph().GetEdgeDataAccessor(u, u, link, "minGap");
    return std::pair{counts.get_data(it).as_int64(), gaps.get_data(it).as_double()};
  };
  require(values(0) == std::pair{int64_t{1}, 1.0}, "renamed shared-neighbor initial");
  g.run("MATCH(x:U{id:1}),(c:C{id:20}) CREATE (x)-[:ATTENDS{yr:2000}]->(c)");
  g.run("MATCH(y:U{id:2}),(c:C{id:20}) CREATE (y)-[:ATTENDS{yr:2000}]->(c)");
  require(values(0) == std::pair{int64_t{2}, 0.0}, "renamed shared-neighbor insert");
  g.run("MATCH (:U{id:1})-[e:ATTENDS]->(:C{id:20}) DELETE e");
  require(values(0) == std::pair{int64_t{1}, 1.0}, "renamed shared-neighbor delete");
  const auto before = g.db.getFillIndexRegistry().GetMaintenanceTiming(
      "LINK(pairCount,minGap)");
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  neug::EmbeddedVersionManager versions;
  auto global = std::make_shared<neug::execution::GlobalQueryCache>(nullptr);
  neug::execution::LocalQueryCache cache(global);
  neug::LocalWalWriter writer(path + "/renamed-wal", 0);
  writer.open();
  const auto u = g.db.schema().get_vertex_label_id("U");
  const auto c = g.db.schema().get_vertex_label_id("C");
  const auto attends = g.db.schema().get_edge_label_id("ATTENDS");
  {
    neug::UpdateTransaction txn(g.db.graph(), allocator, writer, versions,
                                cache, 1, &g.db.getFillIndexRegistry());
    auto vertex = [&](neug::label_t label, int64_t id) {
      neug::vid_t value;
      require(txn.GetVertexIndex(label, neug::Property::from_int64(id), value),
              "renamed shared-neighbor vertex");
      return value;
    };
    const auto campus = vertex(c, 30);
    std::vector<neug::UpdateTransaction::EdgeUpdateGroup> groups{
        {u, c, attends, {},
         {{vertex(u, 1), campus, {neug::Property::from_int64(2000)}},
          {vertex(u, 2), campus, {neug::Property::from_int64(2000)}}}}};
    require(txn.BatchApplyEdgeUpdates(groups).ok(),
            "renamed shared-neighbor MVCC insert");
    const auto after = g.db.getFillIndexRegistry().GetMaintenanceTiming(
        "LINK(pairCount,minGap)");
    require(after.shared_neighbor_min_batches ==
                before.shared_neighbor_min_batches + 1 &&
                after.source_full_refreshes == before.source_full_refreshes,
            "renamed shared-neighbor uses shape-based incremental maintenance");
    require(txn.Commit(), "renamed shared-neighbor commit");
  }
  writer.close();
  require(values(1) == std::pair{int64_t{2}, 0.0},
          "renamed shared-neighbor MVCC materialization");
}

struct RejectWal final : neug::IWalWriter {
  std::string type() const override { return "reject"; }
  void open() override {}
  void close() override {}
  bool append(const char*, size_t) override { return false; }
};
void wal(const std::string& path, bool reject) {
  {
    Graph g(path, true);
    g.setup({"CREATE NODE TABLE A(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
             "CREATE NODE TABLE B(id INT64,x INT64,PRIMARY KEY(id))",
             "CREATE REL TABLE R(FROM A TO B,MANY_ONE)",
             "CREATE (:A {id:1}),(:B {id:1,x:3})",
             "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
             "FILL A(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.x)"});
  }
  {
    Graph g(path);
    neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
    neug::EmbeddedVersionManager versions;
    auto global = std::make_shared<neug::execution::GlobalQueryCache>(nullptr);
    neug::execution::LocalQueryCache cache(global);
    RejectWal rejected;
    neug::LocalWalWriter accepted(path + "/wal", 0);
    neug::IWalWriter& writer =
        reject ? static_cast<neug::IWalWriter&>(rejected) : accepted;
    writer.open();
    {
      neug::UpdateTransaction txn(g.db.graph(), allocator, writer, versions,
                                  cache, 1, &g.db.getFillIndexRegistry());
      auto b = g.db.schema().get_vertex_label_id("B");
      neug::vid_t vid;
      require(txn.GetVertexIndex(b, neug::Property::from_int64(1), vid),
              "WAL source");
      require(
          txn.UpdateVertexProperty(b, vid, 0, neug::Property::from_int64(9)),
          "WAL SET");
      require(g.value("A", 1, "v") == 9, "WAL pushdown before commit");
      require(txn.Commit() != reject, "WAL commit status");
    }
    require(g.value("A", 1, "v") == (reject ? 3 : 9),
            "WAL commit/rollback materialization");
    writer.close();
    // Close with checkpoint disabled: committed data must come from real WAL.
  }
  {
    Graph g(path);
    require(g.value("B", 1, "x") == (reject ? 3 : 9), "WAL replay source");
    require(g.value("A", 1, "v") == (reject ? 3 : 9),
            "WAL replay materialization");
  }
}

void studyMinDeltas(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE ORGANISATION(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
           "CREATE REL TABLE STUDYAT(FROM PERSON TO ORGANISATION,classYear INT64)",
           "CREATE (:PERSON{id:1}),(:PERSON{id:2}),(:ORGANISATION{id:1}),(:ORGANISATION{id:2}),(:ORGANISATION{id:3}),(:ORGANISATION{id:4}),(:ORGANISATION{id:5})",
           "MATCH(a:PERSON{id:1}),(b:PERSON{id:2}) CREATE (a)-[:KNOWS]->(b)",
           "MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:1}) CREATE (p)-[:STUDYAT{classYear:2000}]->(u)",
           "MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:1}) CREATE (p)-[:STUDYAT{classYear:2004}]->(u)",
           "MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:2}) CREATE (p)-[:STUDYAT{classYear:2010}]->(u)",
           "MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:2}) CREATE (p)-[:STUDYAT{classYear:2011}]->(u)",
           "ALTER TABLE KNOWS ADD bi20StudyPairCount INT64 DEFAULT 0",
           "ALTER TABLE KNOWS ADD bi20MinYearGap DOUBLE DEFAULT 0.0",
           "FILL KNOWS(bi20StudyPairCount,bi20MinYearGap) FROM ("
           "MATCH(personA:PERSON)-[:KNOWS]->(personB:PERSON) WITH personA,personB "
           "MATCH(personA)-[a:STUDYAT]->(university:ORGANISATION)<-[b:STUDYAT]-(personB) "
           "RETURN personA.id,personB.id,count(a),min(CASE WHEN cast(a.classYear,'DOUBLE') >= "
           "cast(b.classYear,'DOUBLE') THEN cast(a.classYear,'DOUBLE') - "
           "cast(b.classYear,'DOUBLE') ELSE cast(b.classYear,'DOUBLE') - "
           "cast(a.classYear,'DOUBLE') END))"});
  const auto person = g.db.schema().get_vertex_label_id("PERSON");
  const auto knows = g.db.schema().get_edge_label_id("KNOWS");
  neug::vid_t one, two;
  require(g.db.graph().get_lid(person, neug::Property::from_int64(1), one, 0) &&
              g.db.graph().get_lid(person, neug::Property::from_int64(2), two, 0),
          "study MIN test vertices");
  auto check = [&](int64_t expectedCount, double expectedMin) {
    const auto edges = g.db.graph().GetGenericOutgoingGraphView(
        person, person, knows, 0).get_edges(one);
    const auto counts = g.db.graph().GetEdgeDataAccessor(
        person, person, knows, "bi20StudyPairCount");
    const auto minima = g.db.graph().GetEdgeDataAccessor(
        person, person, knows, "bi20MinYearGap");
    for (auto edge = edges.begin(); edge != edges.end(); ++edge)
      if (edge.get_vertex() == two) {
        const auto actualCount = counts.get_data(edge).as_int64();
        const auto actualMin = minima.get_data(edge).as_double();
        require(actualCount == expectedCount && actualMin == expectedMin,
                "study MIN delta expected (" + std::to_string(expectedCount) +
                    ", " + std::to_string(expectedMin) + ") got (" +
                    std::to_string(actualCount) + ", " +
                    std::to_string(actualMin) + ")");
        return;
      }
    require(false, "study MIN carrier missing");
  };
  check(2, 1.0);
  g.run("MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:3}) CREATE (p)-[:STUDYAT{classYear:2003}]->(u)");
  g.run("MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:3}) CREATE (p)-[:STUDYAT{classYear:2004}]->(u)");
  check(3, 1.0);
  g.run("MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:4}) CREATE (p)-[:STUDYAT{classYear:2000}]->(u)");
  g.run("MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:4}) CREATE (p)-[:STUDYAT{classYear:2000}]->(u)");
  check(4, 0.0);
  g.run("MATCH(p:PERSON{id:1})-[r:STUDYAT]->(u:ORGANISATION{id:3}) DELETE r");
  check(3, 0.0);
  g.run("MATCH(p:PERSON{id:1})-[r:STUDYAT]->(u:ORGANISATION{id:4}) DELETE r");
  check(2, 1.0);
  g.run("MATCH(p:PERSON{id:1}),(u:ORGANISATION{id:5}) CREATE (p)-[:STUDYAT{classYear:2002}]->(u)");
  g.run("MATCH(p:PERSON{id:2}),(u:ORGANISATION{id:5}) CREATE (p)-[:STUDYAT{classYear:2004}]->(u)");
  check(3, 1.0);
  g.run("MATCH(p:PERSON{id:1})-[r:STUDYAT]->(u:ORGANISATION{id:5}) SET r.classYear=2004");
  check(3, 0.0);
  g.run("MATCH(p:PERSON{id:1})-[r:STUDYAT]->(u:ORGANISATION{id:5}) SET r.classYear=2002");
  check(3, 1.0);
  inc_test::DirectMutator mutator(g.db);
  auto& writer = mutator.interface();
  const auto organisation = writer.schema().get_vertex_label_id("ORGANISATION");
  const auto study = writer.schema().get_edge_label_id("STUDYAT");
  neug::vid_t university2, university4;
  require(writer.GetVertexIndex(organisation, neug::Property::from_int64(2), university2) &&
              writer.GetVertexIndex(organisation, neug::Property::from_int64(4), university4),
          "study MIN mixed batch universities");
  std::vector<neug::EdgeUpdateGroup> mixed{
      {person, organisation, study, {{one, university2}},
       {{one, university4, {neug::Property::from_int64(2000)}}}}};
  require(writer.BatchApplyEdgeUpdates(mixed).ok(), "study MIN mixed delete and insert");
  check(3, 0.0);
  g.run("CREATE (:PERSON{id:3})");
  g.run("MATCH(a:PERSON{id:1}),(b:PERSON{id:3}) CREATE (a)-[:KNOWS]->(b)");
  g.run("MATCH(p:PERSON{id:3}),(u:ORGANISATION{id:1}) CREATE (p)-[:STUDYAT{classYear:2006}]->(u)");
  neug::vid_t three;
  require(g.db.graph().get_lid(person, neug::Property::from_int64(3), three, 0),
          "study MIN first candidate person");
  const auto edges = g.db.graph().GetGenericOutgoingGraphView(
      person, person, knows, 0).get_edges(one);
  const auto counts = g.db.graph().GetEdgeDataAccessor(
      person, person, knows, "bi20StudyPairCount");
  const auto minima = g.db.graph().GetEdgeDataAccessor(
      person, person, knows, "bi20MinYearGap");
  bool found = false;
  for (auto edge = edges.begin(); edge != edges.end(); ++edge)
    if (edge.get_vertex() == three) {
      require(counts.get_data(edge).as_int64() == 1 &&
                  minima.get_data(edge).as_double() == 6.0,
              "study MIN first candidate after empty group");
      found = true;
    }
  require(found, "study MIN first candidate carrier");
}

void derivedWitnesses(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE C(id INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)", "CREATE REL TABLE S(FROM B TO C)",
           "CREATE REL TABLE V(FROM A TO C)",
           "CREATE (:A {id:1}),(:B {id:1}),(:B {id:2}),(:C {id:1})",
           "MATCH(a:A),(b:B),(c:C) CREATE(a)-[:R]->(b)-[:S]->(c)",
           "FILL V() FROM (MATCH(a:A)-[:R]->(:B)-[:S]->(c:C) RETURN DISTINCT "
           "a.id,c.id)"});
  g.expect("MATCH(a:A)-[:V]->(:C) RETURN a.id", {1});
  auto duplicate = g.conn->Query(
      "FILL V() FROM (MATCH(a:A)-[:R]->(:B)-[:S]->(c:C) RETURN DISTINCT "
      "a.id,c.id)");
  require(!duplicate, "A24: duplicate derived definition");
  require(g.run("CALL show_indexes() RETURN *").length() == 1,
          "A24: duplicate maintainer");
  g.run("MATCH(:A)-[e:R]->(:B {id:1}) DELETE e");
  g.expect("MATCH(a:A)-[:V]->(:C) RETURN a.id", {1});
  g.run("MATCH(:A)-[e:R]->(:B {id:2}) DELETE e");
  g.expect("MATCH(a:A)-[:V]->(:C) RETURN a.id", {});
}
void floatingSourceMaintenance(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,x DOUBLE,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v DOUBLE DEFAULT 0.0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A {id:1,x:3.0}),(:B {id:1})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
           "FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))"});
  g.expect("MATCH(b:B) WHERE b.v=3.0 RETURN b.id", {1});
  g.run("MATCH(a:A) SET a.x=4.0");
  g.expect("MATCH(b:B) WHERE b.v=4.0 RETURN b.id", {1});
  g.run("CREATE (:A {id:2,x:2.5})");
  g.run("MATCH(a:A {id:2}),(b:B) CREATE(a)-[:R]->(b)");
  g.expect("MATCH(b:B) WHERE b.v=6.5 RETURN b.id", {1});
  g.run("MATCH(a:A {id:2})-[e:R]->() DELETE e");
  g.expect("MATCH(b:B) WHERE b.v=4.0 RETURN b.id", {1});
  require(g.run("CALL show_indexes() RETURN *").length() == 1,
          "floating source remains registered and maintainable");
}

void sourceFailureRecovery(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,x INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE (:A {id:1,x:7})",
           "FILL A(v) FROM (MATCH(a:A) RETURN a.id,a.x)"});
  g.expect("MATCH(a:A) RETURN a.v", {7});
  setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1);
  auto failed = g.conn->Query("MATCH(a:A) SET a.x=9");
  unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
  require(!failed, "A23: injected post-write refresh must fail statement");
  require(g.value("A", 1, "x") == 7 && g.value("A", 1, "v") == 7,
          "A23: source and target roll back together");
  require(g.run("CALL show_indexes() RETURN *").length() == 1,
          "A23: catalog remains inspectable after refresh failure");
  g.run("MATCH(a:A) SET a.x=11");
  require(g.value("A", 1, "v") == 11,
          "A23/A36: refresh resumes after rollback and remains live after commit");
}

void chainedSourceMaintenance(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE C(id INT64,s INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B,MANY_ONE)",
           "CREATE REL TABLE S(FROM A TO C)",
           "CREATE (:A{id:1}),(:B{id:1,x:3}),(:C{id:1})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
           "MATCH(a:A),(c:C) CREATE(a)-[:S]->(c)",
           "FILL A(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.x)",
           "FILL C(s) FROM (MATCH(a:A)-[:S]->(c:C) RETURN c.id,sum(a.v))"});
  require(g.value("C", 1, "s") == 3, "A34: downstream FILL initialization");
  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  {
    neug::EmbeddedTransaction mutation(g.db.graph(), allocator, g.db.GetQueryCache(),
                                       &g.db.getFillIndexRegistry());
    auto b = g.db.schema().get_vertex_label_id("B");
    neug::vid_t id;
    require(mutation.transaction.GetVertexIndex(b, neug::Property::from_int64(1), id), "chain source");
    mutation.transaction.UpdateVertexProperty(b, id, 0, neug::Property::from_int64(9));
    require(g.value("A",1,"v") == 9 && g.value("C",1,"s") == 9,
            "A34: downstream materialization follows managed property updates");
    mutation.transaction.Abort();
  }
  require(g.value("B",1,"x") == 3 && g.value("A",1,"v") == 3 && g.value("C",1,"s") == 3,
          "A34: entire source dependency chain rolls back");
  g.run("MATCH(b:B) SET b.x=11");
  require(g.value("C",1,"s") == 11, "A34: dependency chain remains live after commit");
  g.run("MATCH(a:A),(c:C) CREATE(a)-[:S]->(c)");
  require(g.value("C",1,"s") == 22, "A34: downstream bag multiplicity");
}

void sourceReopen(const std::string& path) {
  {
    Graph g(path, true);
    g.setup({"CREATE NODE TABLE A(id INT64,x INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
             "CREATE (:A {id:1,x:7})",
             "FILL A(v) FROM (MATCH(a:A) RETURN a.id,a.x)"});
    g.run("MATCH(a:A) SET a.x=9");
  }
  {
    Graph g(path, true);
    require(g.value("A", 1, "v") == 9, "A28: source materialization survives reopening");
    g.run("ALTER TABLE A ADD spare INT64 DEFAULT 0");
    g.run("MATCH(a:A) SET a.x=13");
    require(g.value("A", 1, "v") == 13, "A28: catalog replacement retains live source state");
  }
  {
    Graph g(path);
    g.run("CREATE (:A {id:2,x:17})");
    require(g.value("A", 2, "v") == 17, "A28/A36: reopened source subscription remains live");
  }
}

void readinessRoundtrip() {
  using neug::catalog::FillIndexAuxInfo;
  std::unique_ptr<neug::catalog::IndexAuxInfo> copied;
  std::unique_ptr<FillIndexAuxInfo> decoded;
  {
    FillIndexAuxInfo info(neug::catalog::FillEntryType::NODE, "A", "n", "n",
        {"v"}, {}, neug::common::PatternIR{}, "MATCH(n:A) RETURN n.id,n.x");
    info.setAggregateNumericContract(neug::catalog::FillAggregateNumericContract::SOURCE_QUERY_RECOMPUTE);
    info.setRewriteReady(false);
    copied = info.copy();
    require(!copied->cast<FillIndexAuxInfo>().isRewriteReady(), "A28: copy retains disabled readiness");
    auto buffer = info.serialize();
    decoded.reset(FillIndexAuxInfo::deserialize(std::make_unique<neug::common::BufferReader>(
        buffer->getBlobData(), buffer->getSize())));
    require(!decoded->isRewriteReady() && decoded->requiresSourceRecompute(),
            "A28: persisted readiness and source contract round trip");
    info.setRewriteReady(true);
    require(copied->cast<FillIndexAuxInfo>().isRewriteReady(), "A28: catalog copies share live readiness");
  }
  require(copied->cast<FillIndexAuxInfo>().isRewriteReady() && !decoded->isRewriteReady(),
          "A28: readiness ownership survives original aux destruction");
}

void visibleDegreeTimestamps() {
  struct Row { neug::vid_t neighbor; neug::timestamp_t timestamp; };
  const Row rows[] = {{1, 2}, {2, 7}, {3, neug::INVALID_TIMESTAMP}};
  neug::NbrList list;
  list.start_ptr = rows;
  list.end_ptr = rows + 3;
  list.cfg = {sizeof(Row), offsetof(Row, timestamp), 0};
  list.timestamp = 5;
  require(neug::count_visible_neighbors(list) == 1, "A13: future edges and tombstones excluded");
  list.timestamp = 7;
  require(neug::count_visible_neighbors(list) == 2, "A13: newly visible edge counted");
}

void typedRoundtrip() {
  neug::QueryResponse response;
  response.set_row_count(1);
  const double amount = 123456789.12345679;
  response.add_arrays()->mutable_double_array()->add_values(amount);
  response.add_arrays()->mutable_int64_array()->add_values(9007199254740993LL);
  response.add_arrays()->mutable_string_array()->add_values(
      "comma,value;:text");
  neug::QueryResult result(response);
  const auto values = neug::test::exact_row_values(result, 0);
  require(std::stod(values[0]) == amount, "B5: double sample roundtrip");
  require(std::stoll(values[1]) == 9007199254740993LL,
          "B5: INT64 sample roundtrip");
  require(values[2] == "comma,value;:text", "B5: string sample escaping");
}

void rebuildState(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO A)",
           "CREATE REL TABLE K(FROM A TO A,c INT64 DEFAULT 7,ONE_ONE)",
           "CREATE (:A {id:1}),(:A {id:2})",
           "MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R]->(b),(a)-[:K]->(b)"});
  auto drop = [&](const std::string& table) {
    auto indexes = g.run("CALL show_indexes() RETURN *");
    require(indexes.length() == 1, "one index before rebuild");
    const auto name = indexes.response().arrays(1).string_array().values(0);
    g.run("CALL drop_index('" + table + "','" + name + "')");
  };
  const std::string node =
      "FILL A(c) FROM (MATCH(a:A)-[:R]->(b:A) RETURN a.id,count(b))";
  g.run(node);
  require(g.value("A", 1, "c") == 1, "node rebuild initial");
  drop("A");
  g.run("MATCH ()-[e:R]->() DELETE e");
  g.run(node);
  require(g.value("A", 1, "c") == 0, "A25: node stale public/hidden state");
  drop("A");
  g.run("MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R]->(b)");
  const std::string rel =
      "FILL K(c) FROM (MATCH(a:A)-[k:K]->(b:A),(a)-[:R]->(x:A) RETURN "
      "a.id,b.id,count(x))";
  g.run(rel);
  g.expect("MATCH ()-[k:K]->() RETURN k.c", {1});
  drop("K");
  g.run("MATCH ()-[e:R]->() DELETE e");
  g.run(rel);
  // A host with no source rows keeps the declared DEFAULT (selection).
  g.expect("MATCH ()-[k:K]->() RETURN k.c", {7});
  g.expect("MATCH(a:A)-[k:K]->(b:A),(a)-[:R]->(x:A) RETURN count(x)", {0});
}
void protectedParallelFill(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A {id:1,x:3}),(:B {id:1})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)",
           "FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))"});
  auto result = g.conn->QueryParallelNodeFills(
      {"FILL A(x) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,SUM(b.id))"}, 1);
  require(!result, "A37: parallel FILL must reject writing a watched source");
  require(g.value("A", 1, "x") == 3 && g.value("B", 1, "v") == 3,
          "A37: rejected FILL cleared source/derived values");
}
void duplicateCarrierRows(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,v INT64 DEFAULT 7,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A {id:1}),(:B {id:1,x:3}),(:B {id:2,x:5})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)"});
  auto result =
      g.conn->Query("FILL A(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.x)");
  require(!result, "A27: ambiguous node witnesses must be rejected");
  require(g.value("A", 1, "v") == 7,
          "A27: rejected FILL changed public values");
  require(g.run("CALL show_indexes() RETURN *").length() == 0,
          "A27: rejected FILL published catalog entry");
}

void bulkPropertyRollback(const std::string& path) {
  Graph g(path);
  g.setup({"CREATE NODE TABLE A(id INT64,c INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO A,w INT64)",
           "CREATE (:A {id:1}),(:A {id:2}),(:A {id:3}),(:A {id:4})",
           "MATCH(a:A {id:1}),(b:A {id:2}) CREATE(a)-[:R {w:7}]->(b)",
           "MATCH(a:A {id:3}),(b:A {id:4}) CREATE(a)-[:R {w:7}]->(b)",
           "FILL A(c) FROM (MATCH(a:A)-[e:R]->(b:A) WHERE e.w>5 RETURN "
           "a.id,count(b))"});
  auto a = g.db.schema().get_vertex_label_id("A");
  neug::vid_t bad;
  require(g.db.graph().get_lid(a, neug::Property::from_int64(3), bad, 0),
          "bulk fault source");
  auto c = g.db.schema().get_vertex_schema(a)->get_property_index("c");
  g.db.graph().UpdateVertexProperty(a, bad, c, neug::Property::from_int64(0),
                                    0);
  inc_test::DirectMutator mutator(g.db);
  bool failed = false;
  try {
    auto status = mutator.interface().BatchUpdateEdgePropertiesConstant(
        a, a, g.db.schema().get_edge_label_id("R"), {"w"},
        {neug::Property::from_int64(0)}, 1);
    failed = !status.ok();
  } catch (const std::exception&) { failed = true; }
  require(failed, "bulk maintenance fault must fail");
  g.expect("MATCH ()-[e:R]->() RETURN e.w", {7, 7});
  require(g.value("A", 1, "c") == 1 && g.value("A", 3, "c") == 0,
          "A33: bulk property rollback");
}

void uncheckpointedFill(const std::string& path) {
  {
    Graph g(path, true);
    g.setup({"CREATE NODE TABLE A(id INT64,x INT64,PRIMARY KEY(id))",
             "CREATE NODE TABLE B(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
             "CREATE REL TABLE R(FROM A TO B)",
             "CREATE (:A {id:1,x:3}),(:B {id:1})",
             "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)"});
  }
  {
    Graph g(path);
    g.run("FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))");
    require(g.value("B", 1, "v") == 3, "A32: runtime FILL readiness");
    require(g.run("CALL show_indexes() RETURN *").length() == 1,
            "A32: runtime index");
    // No graph checkpoint: emulate losing the private mappings after FILL.
  }
  {
    Graph g(path);
    require(g.run("CALL show_indexes() RETURN *").length() == 0,
            "A32: uncheckpointed FILL survived as READY");
    require(g.value("B", 1, "v") == 0,
            "A32: expected original graph checkpoint");
  }
}

void crashChild(const std::string& path, const std::string& mode, int ready) {
  Graph g(path);
  if (mode == "fill") {
    g.run("FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))");
    require(g.value("B", 1, "v") == 3, "child FILL");
  } else {
    neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
    neug::EmbeddedVersionManager versions;
    neug::execution::LocalQueryCache cache(
        std::make_shared<neug::execution::GlobalQueryCache>(nullptr));
    neug::LocalWalWriter writer(path + "/wal", 0);
    writer.open();
    neug::UpdateTransaction txn(g.db.graph(), allocator, writer, versions,
                                cache, 1, &g.db.getFillIndexRegistry());
    auto a = g.db.schema().get_vertex_label_id("A");
    neug::vid_t vid;
    require(txn.GetVertexIndex(a, neug::Property::from_int64(1), vid),
            "child WAL source");
    require(txn.UpdateVertexProperty(a, vid, 0, neug::Property::from_int64(9)),
            "child WAL SET");
    require(g.value("B", 1, "v") == 9, "child WAL materialization");
    if (mode == "commit")
      require(txn.Commit(), "child WAL commit");
    else
      txn.Abort();
    writer.close();
  }
  require(write(ready, "R", 1) == 1, "child handshake");
  for (;;)
    pause();
}
void crashRecovery(const std::string& root, const std::string& executable) {
  for (const std::string mode : {"fill", "commit", "abort"}) {
    const auto path = root + "/" + mode;
    {
      Graph g(path, true);
      g.setup(
          {"CREATE NODE TABLE A(id INT64,x INT64,PRIMARY KEY(id))",
           "CREATE NODE TABLE B(id INT64,v INT64 DEFAULT 0,PRIMARY KEY(id))",
           "CREATE REL TABLE R(FROM A TO B)",
           "CREATE (:A {id:1,x:3}),(:B {id:1})",
           "MATCH(a:A),(b:B) CREATE(a)-[:R]->(b)"});
      if (mode != "fill")
        g.run("FILL B(v) FROM (MATCH(a:A)-[:R]->(b:B) RETURN b.id,SUM(a.x))");
    }
    int channel[2];
    require(pipe(channel) == 0, "pipe");
    const auto pid = fork();
    require(pid >= 0, "fork");
    if (pid == 0) {
      close(channel[0]);
      const auto descriptor = std::to_string(channel[1]);
      execl(executable.c_str(), executable.c_str(), "--crash-child",
            path.c_str(), mode.c_str(), descriptor.c_str(), nullptr);
      _exit(127);
    }
    close(channel[1]);
    pollfd descriptor{channel[0], POLLIN, 0};
    char signal = 0;
    const bool ready = poll(&descriptor, 1, 30000) > 0 &&
                       read(channel[0], &signal, 1) == 1 && signal == 'R';
    close(channel[0]);
    kill(pid, SIGKILL);
    int status = 0;
    require(waitpid(pid, &status, 0) == pid, "waitpid");
    require(ready && WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL,
            "child did not reach the crash checkpoint");
    // This engine uses PID lockfiles. Remove only our confirmed-dead child's
    // exact temporary lock, never an unrelated database/process lock.
    const auto lock = path + "/neugdb.lock";
    std::ifstream file(lock);
    std::string contents;
    std::getline(file, contents);
    file.close();
    require(contents == "WRITE:" + std::to_string(pid),
            "unexpected child database lock");
    require(std::filesystem::remove(lock), "remove dead-child lock");
    Graph recovered(path);
    if (mode == "fill") {
      require(recovered.run("CALL show_indexes() RETURN *").length() == 0,
              "A32: crash exposed uncheckpointed READY index");
      require(recovered.value("B", 1, "v") == 0,
              "A32: graph baseline after crash");
    } else {
      const auto value = mode == "commit" ? 9 : 3;
      require(recovered.value("A", 1, "x") == value &&
                  recovered.value("B", 1, "v") == value,
              "crash recovery source/materialization atomicity");
    }
  }
}

}  // namespace
int main(int argc, char** argv) {
  if (argc == 5 && std::string(argv[1]) == "--crash-child") {
    try {
      crashChild(argv[2], argv[3], std::stoi(argv[4]));
    } catch (const std::exception& error) {
      std::cerr << error.what() << std::endl;
      return 1;
    }
  }
  setenv("NEUG_KEEP_EMPTY_FILL_INDEX", "1", 1);
  char root[] = "/tmp/neug_inc_audit_XXXXXX";
  require(mkdtemp(root) != nullptr, "mkdtemp");
  try {
    groupSourceConstraint(std::string(root) + "/group-source");
    for (bool fallback : {false, true}) {
      if (fallback)
        setenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE", "1", 1);
      else
        unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
      std::string suffix = fallback ? "fallback" : "default";
      undirected(std::string(root) + "/undirected-" + suffix);
      renamedReplyTree(std::string(root) + "/renamed-reply-" + suffix);
      renamedSparseWindow(std::string(root) + "/renamed-window-" + suffix);
      physicalBatch(std::string(root) + "/batch-" + suffix);
      carrier(std::string(root) + "/carrier-" + suffix);
      abortProperty(std::string(root) + "/abort-" + suffix);
      pushdownAbort(std::string(root) + "/pushdown-" + suffix);
      failedMaintenance(std::string(root) + "/failure-" + suffix);
      bulkPropertyRollback(std::string(root) + "/bulk-failure-" + suffix);
      nodeOnlyMaintenance(std::string(root) + "/node-only-" + suffix);
      directExtrema(std::string(root) + "/extrema-" + suffix);
      multiOutputExtrema(std::string(root) + "/multi-extrema-" + suffix);
      recursiveWalkExtrema(std::string(root) + "/walk-extrema-" + suffix);
      recursiveFilteredExtrema(std::string(root) + "/filtered-walk-extrema-" + suffix);
      recursiveInternalNodeExtrema(std::string(root) + "/internal-node-" + suffix, "");
      recursiveStepFilteredExtrema(std::string(root) + "/step-filtered-walk-" + suffix);
      mixedRecursiveBounds(std::string(root) + "/mixed-recursive-" + suffix, false);
      mixedRecursiveBounds(std::string(root) + "/mixed-open-recursive-" + suffix, true);
      boundedRelationshipExtrema(std::string(root) + "/bounded-rel-extrema-" + suffix);
      boundedRecursiveExtrema(std::string(root) + "/bounded-walk-extrema-" + suffix);
      for (const std::string mode : {"TRAIL", "ACYCLIC"}) {
        zeroLowerBoundExtrema(std::string(root) + "/bounded-" + mode + suffix, mode);
        recursiveInternalNodeExtrema(std::string(root) + "/internal-node-" + mode + suffix, mode);
        positiveDepthTypedExtrema(std::string(root) + "/typed-" + mode + suffix, mode);
        positiveDepthCycleExtrema(std::string(root) + "/cycle-" + mode + suffix, mode);
      }
      stringExtrema(std::string(root) + "/string-extrema-" + suffix);
      filteredExtrema(std::string(root) + "/filtered-extrema-" + suffix);
      zeroAndNullExtrema(std::string(root) + "/zero-null-extrema-" + suffix);
      filteredRelationshipExtrema(std::string(root) + "/filtered-rel-extrema-" + suffix);
      multiOutputRelationshipExtrema(std::string(root) + "/multi-rel-extrema-" + suffix);
      zeroRelationshipExtremum(std::string(root) + "/zero-rel-extrema-" + suffix);
      threeHopExtremum(std::string(root) + "/three-hop-extrema-" + suffix);
      edgeExtrema(std::string(root) + "/edge-extrema-" + suffix);
      twoHopEdgeExtrema(std::string(root) + "/two-hop-edge-extrema-" + suffix);
      doubleExtrema(std::string(root) + "/double-extrema-" + suffix);
      mixedEdgeDelta(std::string(root) + "/mixed-delta-" + suffix);
      twoHopExtrema(std::string(root) + "/two-hop-extrema-" + suffix);
      mixedReplyTreeKeys(std::string(root) + "/reply-tree-mixed-" + suffix);
      renamedThreeHopCount(std::string(root) + "/renamed-three-hop-" + suffix);
      renamedTwoHopDerived(std::string(root) + "/renamed-two-hop-" + suffix);
      renamedRootEntryLookup(std::string(root) + "/renamed-root-" + suffix);
      recursiveForestParentEntry(std::string(root) + "/forest-root-" + suffix);
      renamedBranchedCount(std::string(root) + "/renamed-branched-" + suffix);
      mixedStudyPair(std::string(root) + "/mixed-study-pair-" + suffix);
      renamedStudyPair(std::string(root) + "/renamed-study-pair-" + suffix);
      studyMinDeltas(std::string(root) + "/study-min-deltas-" + suffix);
      derivedWitnesses(std::string(root) + "/witness-" + suffix);
      floatingSourceMaintenance(std::string(root) + "/floating-" + suffix);
      sourceFailureRecovery(std::string(root) + "/source-failure-" + suffix);
      chainedSourceMaintenance(std::string(root) + "/chain-" + suffix);
      rebuildState(std::string(root) + "/rebuild-" + suffix);
      protectedParallelFill(std::string(root) + "/protected-" + suffix);
      duplicateCarrierRows(std::string(root) + "/duplicate-" + suffix);
      std::cout << "PASS maintenance audit " << suffix << std::endl;
    }
    unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
    for (int occurrence : {0, 1}) {
      setenv("NEUG_TEST_FAIL_AGGREGATE_OCCURRENCE", std::to_string(occurrence).c_str(), 1);
      physicalBatch(std::string(root) + "/occurrence-failure-" + std::to_string(occurrence));
    }
    unsetenv("NEUG_TEST_FAIL_AGGREGATE_OCCURRENCE");
    uncheckpointedFill(std::string(root) + "/uncheckpointed");
    sourceReopen(std::string(root) + "/source-reopen");
    readinessRoundtrip();
    visibleDegreeTimestamps();
    typedRoundtrip();
    checkpoint(std::string(root) + "/checkpoint");
    wal(std::string(root) + "/wal-commit", false);
    wal(std::string(root) + "/wal-reject", true);
    crashRecovery(std::string(root) + "/crash",
                  std::filesystem::absolute(argv[0]).string());
    std::cout << "AUDIT_RESULT PASS" << std::endl;
    std::cout << "DATABASES " << root << std::endl;
    return 0;
  } catch (const std::exception& e) {
    std::cerr << "FAIL " << e.what() << " databases=" << root << std::endl;
    return 1;
  }
}
