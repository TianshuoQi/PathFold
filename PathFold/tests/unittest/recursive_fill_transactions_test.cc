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
// Typed recursive branches must maintain the RETURN direction and the
// independent zero-hop partition through real AP/TP writes and reload.
#include <gtest/gtest.h>

#include <cstdlib>
#include <filesystem>
#include <functional>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

class RecursiveFillTransactions : public ::testing::TestWithParam<bool> {
 protected:
  using Pair = std::pair<int64_t, int64_t>;
  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open recursive fixture");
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
                    "neug-recursive-fill-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create recursive fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    execute("CREATE NODE TABLE Branch(id INT64 PRIMARY KEY)");
    execute("CREATE NODE TABLE Root(id INT64 PRIMARY KEY)");
    execute("CREATE(:Branch {id:1}),(:Branch {id:2}),(:Branch {id:3})");
    execute("CREATE(:Root {id:100}),(:Root {id:200}),(:Root {id:300})");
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
  void link(int64_t child, const std::string& type, int64_t parent) {
    execute("MATCH(a:Branch),(b:" + type + ") WHERE a.id=" +
        std::to_string(child) + " AND b.id=" + std::to_string(parent) +
        " CREATE(a)-[:Parent]->(b)");
  }
  void unlink(int64_t child, const std::string& type, int64_t parent) {
    execute("MATCH(a:Branch)-[e:Parent]->(b:" + type + ") WHERE a.id=" +
        std::to_string(child) + " AND b.id=" + std::to_string(parent) +
        " DELETE e");
  }
  void install(bool childParents = true) {
    execute(childParents
        ? "CREATE REL TABLE Parent(FROM Branch TO Branch,FROM Branch TO Root)"
        : "CREATE REL TABLE Parent(FROM Branch TO Root)");
    link(1, "Root", 100);
    if (childParents) link(2, "Branch", 1);
    link(3, "Root", 200);
    execute(GetParam() ? "CREATE REL TABLE Materialized(FROM Root TO Branch)"
                       : "CREATE REL TABLE Materialized(FROM Branch TO Root)");
    execute("CREATE REL TABLE RootIdentity(FROM Root TO Root)");
    const std::string prefix =
        "MATCH(a:Branch:Root)-[:Parent*0..]->(b:Root) "
        "WITH DISTINCT a AS child,b AS root ";
    execute("FILL Materialized() FROM (" + prefix +
        "WHERE label(child)='Branch' AND label(root)='Root' RETURN " +
        (GetParam() ? "root,child" : "child,root") + ")");
    execute("FILL RootIdentity() FROM (" + prefix +
        "WHERE label(child)='Root' AND label(root)='Root' RETURN " +
        (GetParam() ? "root,child" : "child,root") + ")");
    db->RefreshFillRegistry();
  }
  std::vector<Pair> rows(const std::string& query) {
    const auto result = connection->Query(query, "read");
    require(static_cast<bool>(result), query +
        (result ? "" : "\n" + result.error().ToString()));
    const auto& response = result.value().response();
    std::vector<Pair> output;
    for (size_t row = 0; row < response.row_count(); ++row)
      output.emplace_back(response.arrays(0).int64_array().values(row),
                          response.arrays(1).int64_array().values(row));
    return output;
  }
  void check(const std::vector<Pair>& expected,
             const std::vector<int64_t>& roots = {100, 200, 300}) {
    SCOPED_TRACE("recursive fixture check " + std::to_string(++checkSequence));
    // Explicit rows catch a shared visibility defect in source and view.
    EXPECT_EQ(rows("MATCH(a:Branch)-[:Parent*1..]->(b:Root) "
                   "RETURN a.id AS child,b.id AS root ORDER BY child,root"), expected);
    const auto pattern = GetParam()
        ? "MATCH(b:Root)-[:Materialized]->(a:Branch) "
        : "MATCH(a:Branch)-[:Materialized]->(b:Root) ";
    EXPECT_EQ(rows(std::string(pattern) +
        "RETURN a.id AS child,b.id AS root ORDER BY child,root"), expected);
    std::vector<Pair> identities;
    for (const auto id : roots) identities.emplace_back(id, id);
    EXPECT_EQ(rows("MATCH(a:Root)-[:RootIdentity]->(b:Root) "
                   "RETURN a.id AS child,b.id AS root ORDER BY child,root"), identities);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action,
                   bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      action(txn);
      if (commit) require(txn.Commit(), "Recursive transaction commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
  }
  void edgeWrite(int64_t child, int64_t root, bool remove, bool commit) {
    transaction([&](auto& txn) {
      const auto source = txn.schema().get_vertex_label_id("Branch");
      const auto target = txn.schema().get_vertex_label_id("Root");
      const auto edge = txn.schema().get_edge_label_id("Parent");
      neug::vid_t a, b;
      require(txn.GetVertexIndex(source, neug::Property::from_int64(child), a), "Missing child");
      require(txn.GetVertexIndex(target, neug::Property::from_int64(root), b), "Missing root");
      require(remove ? txn.DeleteEdges(source, a, target, b, edge)
                     : txn.AddEdge(source, a, target, b, edge, {}), "Cannot change parent");
    }, commit);
  }
  neug::vid_t deleteRoot(int64_t id, bool commit) {
    neug::vid_t deleted;
    transaction([&](auto& txn) {
      const auto label = txn.schema().get_vertex_label_id("Root");
      require(txn.GetVertexIndex(label, neug::Property::from_int64(id), deleted), "Missing root");
      require(txn.DeleteVertex(label, deleted), "Cannot delete root");
    }, commit);
    return deleted;
  }
  void checkNoPhysicalIdentity(neug::vid_t deleted) {
    // Query scans hide deleted vertices. Inspect the adjacency as well, so a
    // stale self-edge cannot pass by merely becoming unreachable to scans.
    // Use a real snapshot: the graph-view default timestamp is UINT32_MAX,
    // which also exposes tombstone slots whose timestamp is UINT32_MAX.
    const auto root = db->schema().get_vertex_label_id("Root");
    const auto edge = db->schema().get_edge_label_id("RootIdentity");
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetReadTransaction();
      const auto view = txn.graph().GetGenericOutgoingGraphView(
          root, root, edge, txn.timestamp());
      const auto adjacent = view.get_edges(deleted);
      EXPECT_EQ(adjacent.begin(), adjacent.end());
      require(txn.Commit(), "Recursive read transaction commit failed");
      service->Stop();
    }
    connection = db->Connect();
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    open();
  }
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
  std::string directory, previousRewrite;
  bool hadRewrite = false;
  size_t checkSequence = 0;
};

TEST_P(RecursiveFillTransactions, APDeleteReattachAndRootLifecycle) {
  install();
  check({{1, 100}, {2, 100}, {3, 200}});
  unlink(1, "Root", 100);
  check({{3, 200}});
  link(1, "Root", 200);
  check({{1, 200}, {2, 200}, {3, 200}});
  // New roots affect only RootIdentity: Materialized has no Root/Root table.
  execute("CREATE(:Root {id:400})");
  check({{1, 200}, {2, 200}, {3, 200}}, {100, 200, 300, 400});
  execute("MATCH(r:Root {id:300}) DETACH DELETE r");
  unlink(1, "Root", 200);
  link(1, "Root", 100);
  check({{1, 100}, {2, 100}, {3, 200}}, {100, 200, 400});
  reopen();
  check({{1, 100}, {2, 100}, {3, 200}}, {100, 200, 400});
}

TEST_P(RecursiveFillTransactions, TPAbortCommitReloadAndNoZeroHopResurrection) {
  install();
  check({{1, 100}, {2, 100}, {3, 200}});
  edgeWrite(1, 100, true, false);
  check({{1, 100}, {2, 100}, {3, 200}});
  edgeWrite(1, 100, true, true);
  check({{3, 200}});
  edgeWrite(1, 200, false, false);
  check({{3, 200}});
  edgeWrite(1, 200, false, true);
  check({{1, 200}, {2, 200}, {3, 200}});
  deleteRoot(300, false);
  check({{1, 200}, {2, 200}, {3, 200}});
  const auto deleted = deleteRoot(300, true);
  check({{1, 200}, {2, 200}, {3, 200}}, {100, 200});
  checkNoPhysicalIdentity(deleted);
  edgeWrite(1, 200, true, true);
  edgeWrite(1, 100, false, true);
  check({{1, 100}, {2, 100}, {3, 200}}, {100, 200});
  checkNoPhysicalIdentity(deleted);
  reopen();
  check({{1, 100}, {2, 100}, {3, 200}}, {100, 200});
  checkNoPhysicalIdentity(deleted);
}

TEST_P(RecursiveFillTransactions, MissingChildParentSubtableIsAnEmptySubtree) {
  install(false);
  check({{1, 100}, {3, 200}});
  unlink(1, "Root", 100);
  check({{3, 200}});
  edgeWrite(1, 200, false, true);
  check({{1, 200}, {3, 200}});
  edgeWrite(1, 200, true, false);
  check({{1, 200}, {3, 200}});
}

TEST_P(RecursiveFillTransactions, ParallelBatchUsesTheReturnedEndpointOrder) {
  install();
  constexpr int64_t count = 520;
  std::vector<Pair> expected{{1, 100}, {2, 100}, {3, 200}};
  for (int64_t i = 0; i < count; ++i) expected.emplace_back(1000 + i, 100);
  transaction([&](auto& txn) {
    const auto branch = txn.schema().get_vertex_label_id("Branch");
    const auto root = txn.schema().get_vertex_label_id("Root");
    const auto parent = txn.schema().get_edge_label_id("Parent");
    neug::vid_t target;
    require(txn.GetVertexIndex(root, neug::Property::from_int64(100), target), "Missing root");
    std::vector<std::pair<neug::vid_t, neug::vid_t>> edges;
    for (int64_t i = 0; i < count; ++i) {
      neug::vid_t child;
      require(txn.AddVertex(branch, neug::Property::from_int64(1000 + i), {}, child), "Cannot add child");
      edges.emplace_back(child, target);
    }
    const auto status = txn.BatchAddEdges(branch, root, parent, edges);
    require(status.ok(), status.ToString());
  }, true);
  check(expected);
  for (const bool commit : {false, true}) {
    transaction([&](auto& txn) {
      const auto branch = txn.schema().get_vertex_label_id("Branch");
      const auto root = txn.schema().get_vertex_label_id("Root");
      const auto parent = txn.schema().get_edge_label_id("Parent");
      neug::vid_t target;
      require(txn.GetVertexIndex(root, neug::Property::from_int64(100), target), "Missing root");
      std::vector<std::tuple<neug::vid_t, neug::vid_t>> edges;
      for (int64_t i = 0; i < count; ++i) {
        neug::vid_t child;
        require(txn.GetVertexIndex(branch, neug::Property::from_int64(1000 + i), child), "Missing child");
        edges.emplace_back(child, target);
      }
      const auto status = txn.BatchDeleteEdges(branch, root, parent, edges);
      require(status.ok(), status.ToString());
    }, commit);
    check(commit ? std::vector<Pair>{{1, 100}, {2, 100}, {3, 200}} : expected);
  }
}

INSTANTIATE_TEST_SUITE_P(ReturnDirection, RecursiveFillTransactions,
                        ::testing::Bool());
}  // namespace
