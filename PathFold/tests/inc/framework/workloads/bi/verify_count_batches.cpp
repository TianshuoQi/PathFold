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
#include <filesystem>
#include <iostream>

#include "framework/test_common.h"
#include "framework/workload_specs.h"
#include "framework/workloads/bi/validation.h"
#include "neug/transaction/embedded_transaction.h"
#include "glog/logging.h"

namespace {
class CapturedWal : public neug::IWalWriter {
 public:
  std::string type() const override { return "count-test"; }
  void open() override {}
  void close() override {}
  bool append(const char* data, size_t length) override {
    if (fail) return false;
    records.emplace_back(data, length);
    return true;
  }
  bool fail{false};
  std::vector<std::string> records;
};

bool checkRedoReuse(neug::NeugDB& db, neug::Connection& connection,
                    neug::Allocator& allocator) {
  if (!inc_test::execute(connection, "ALTER TABLE PERSON ADD redoProbe INT64"))
    return false;
  const auto label = db.schema().get_vertex_label_id("PERSON");
  const auto property = db.schema().get_vertex_schema(label)->get_property_index("redoProbe");
  const auto column = db.graph().GetVertexPropertyColumn(label, property);
  neug::EmbeddedVersionManager versions;
  neug::execution::LocalQueryCache cache(
      std::make_shared<neug::execution::GlobalQueryCache>(nullptr));
  CapturedWal wal;
  using Updates = std::vector<std::pair<neug::vid_t, neug::Property>>;
  const size_t count = std::min<size_t>(20000, db.graph().LidNum(label));
  auto updates = [&](int64_t value) {
    Updates rows;
    for (size_t i = 0; i < count; ++i)
      rows.emplace_back(i, neug::Property::from_int64(value));
    return rows;
  };
  auto expected = [&](const Updates& rows) {
    neug::InArchive bytes;
    bytes.Resize(sizeof(neug::WalHeader));
    std::vector<std::pair<neug::Property, neug::Property>> values;
    for (const auto& [vertex, value] : rows)
      values.emplace_back(neug::Property::from_int64(vertex + 1), value);
    neug::UpdateVertexPropBatchRedo::Serialize(bytes, label, property, values);
    auto* header = reinterpret_cast<neug::WalHeader*>(bytes.GetBuffer());
    header->timestamp = 0; header->type = 1;
    header->length = bytes.GetSize() - sizeof(neug::WalHeader);
    return std::string(bytes.GetBuffer(), bytes.GetSize());
  };
  auto commit = [&](const Updates& rows) {
    neug::UpdateTransaction transaction(db.graph(), allocator, wal, versions, cache, 0);
    return transaction.UpdateVertexPropertyBatch(label, property, rows, 1) && transaction.Commit();
  };
  for (int64_t value : {1, 2}) {
    const auto rows = updates(value);
    if (!commit(rows) || wal.records.back() != expected(rows)) return false;
  }
  {
    neug::UpdateTransaction transaction(db.graph(), allocator, wal, versions, cache, 0);
    if (!transaction.UpdateVertexPropertyBatch(label, property, updates(3), 1)) return false;
    transaction.Abort();
  }
  wal.fail = true;
  if (commit(updates(4))) return false;
  wal.fail = false;
  if (wal.records.size() != 2) return false;
  for (size_t i = 0; i < count; ++i)
    if (column->get_prop(i).as_int64() != 2) return false;
  const Updates one{{0, neug::Property::from_int64(5)}};
  if (!commit(one) || wal.records.back() != expected(one)) return false;
  {
    neug::UpdateTransaction outer(db.graph(), allocator, wal, versions, cache, 0);
    if (!outer.UpdateVertexPropertyBatch(label, property, {{0, neug::Property::from_int64(8)}}, 1)) return false;
    const Updates inner{{1, neug::Property::from_int64(9)}};
    if (!commit(inner) || wal.records.back() != expected(inner)) return false;
    outer.Abort();
  }
  if (column->get_prop(0).as_int64() != 5 || column->get_prop(1).as_int64() != 9) return false;
  const Updates last{{0, neug::Property::from_int64(6)}};
  if (!commit(last) || wal.records.back() != expected(last) || wal.records.size() != 5) return false;
  std::cout << "REDO_REUSE_COMMIT_ABORT_FAILURE_NESTED PASS rows=" << count << '\n';
  return true;
}
}  // namespace

// Exercise zero-group transitions and physical-edge multiplicity on both
// sides of the two-hop count, including BI5's hidden row-count column.
int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  if ((argc < 2 || argc > 4) || std::filesystem::exists(argv[1]))
    return 2;
  const size_t parallelEdges = argc >= 3 ? std::stoull(argv[2]) : 0;
  const size_t extraPersons = argc == 4 ? std::stoull(argv[3]) : 0;
  neug::NeugDB db;
  db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false,
          false);
  auto connection = db.Connect();
  for (const auto* query :
       {"CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id))",
        "CREATE NODE TABLE POST(id INT64, PRIMARY KEY(id))",
        "CREATE NODE TABLE COMMENT(id INT64, PRIMARY KEY(id))",
        "CREATE REL TABLE LIKES(FROM PERSON TO POST, FROM PERSON TO COMMENT, "
        "creationDate TIMESTAMP)",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO "
        "PERSON, creationDate TIMESTAMP)",
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO "
        "COMMENT, creationDate TIMESTAMP)",
        "CREATE (:PERSON {id:1}), (:PERSON {id:2}), (:PERSON {id:3}), (:POST "
        "{id:10}), (:POST {id:11}), (:COMMENT {id:20}), (:COMMENT {id:21})",
        "MATCH (p:PERSON {id:1}), (m:POST {id:10}) CREATE (p)-[:LIKES]->(m), "
        "(p)-[:LIKES]->(m), (m)-[:HASCREATOR]->(p), (m)-[:HASCREATOR]->(p)",
        "MATCH (p:PERSON {id:2}), (m:POST {id:10}) CREATE (p)-[:LIKES]->(m), "
        "(m)-[:HASCREATOR]->(p)",
        "MATCH (p:PERSON {id:2}), (m:COMMENT {id:20}) CREATE "
        "(p)-[:LIKES]->(m), (p)-[:LIKES]->(m), (m)-[:HASCREATOR]->(p), "
        "(m)-[:HASCREATOR]->(p)",
        "MATCH (c:COMMENT {id:20}), (m:POST {id:10}) CREATE "
        "(c)-[:REPLYOF]->(m), (c)-[:REPLYOF]->(m)",
        "MATCH (c:COMMENT {id:21}), (m:COMMENT {id:20}) CREATE "
        "(c)-[:REPLYOF]->(m), (c)-[:REPLYOF]->(m)",
        "MATCH (p:PERSON {id:1}), (m:POST {id:11}) CREATE (p)-[:LIKES]->(m)"}) {
    if (!inc_test::execute(*connection, query))
      return 1;
  }
  inc_test::DirectMutator mutator(db);
  neug::Allocator fixtureAllocator(neug::MemoryStrategy::kMemoryOnly, "");
  // Cross the compact COUNT domain boundary and exercise a target VID at
  // its upper end. Counts must still preserve physical multiplicity and
  // transitions to zero after every edge is removed.
  if (extraPersons) {
    const auto person = db.schema().get_vertex_label_id("PERSON");
    neug::EmbeddedTransaction fixtureTransaction(
        db.graph(), fixtureAllocator, nullptr, &db.getFillIndexRegistry());
    auto& fixture = fixtureTransaction.transaction;
    for (size_t i = 0; i < extraPersons; ++i) {
      neug::vid_t vertex;
      if (!fixture.AddVertex(
              person, neug::Property::from_int64(4 + i), {}, vertex))
        return 1;
    }
    // Populate independent paths as well as parallel edges. A large target
    // domain should exercise dense partials without a quadratic fixture
    // dominated by removing tens of thousands of parallel edges.
    const auto post = db.schema().get_vertex_label_id("POST");
    using Edges = std::vector<std::tuple<neug::vid_t, neug::vid_t,
                                         std::vector<neug::Property>>>;
    Edges likes, creators;
    const std::vector<neug::Property> properties{
        neug::Property::from_datetime(neug::DateTime("2012-01-01"))};
    const auto paths = extraPersons / 2 + 4;
    for (size_t i = 0; i < paths; ++i) {
      neug::vid_t message;
      if (!fixture.AddVertex(post, neug::Property::from_int64(1000 + i), {}, message))
        return 1;
      likes.emplace_back(0, message, properties);
      creators.emplace_back(message, 3 + (i * 2) % extraPersons, properties);
    }
    if (!fixture.BatchAddEdges(person, post, db.schema().get_edge_label_id("LIKES"), likes).ok() ||
        !fixture.BatchAddEdges(post, person, db.schema().get_edge_label_id("HASCREATOR"), creators).ok() ||
        !fixture.Commit())
      return 1;
    if (!inc_test::execute(*connection,
            "MATCH (m:POST {id:10}), (p:PERSON {id:" +
            std::to_string(extraPersons + 3) +
            "}) CREATE (m)-[:HASCREATOR]->(p)"))
      return 1;
    mutator.refresh();
  }
  // Large batches enter the parallel fused-count reduction. Keep the two
  // large tables on different messages to bound the reference path count.
  const inc_test::EdgeGroup largeLikes{
      "LIKES_POST", {{"PERSON", "LIKES", "POST", {"creationDate"}, {}}}, {}};
  const inc_test::EdgeGroup largeCreators{
      "HASCREATOR_POST",
      {{"POST", "HASCREATOR", "PERSON", {"creationDate"}, {}}},
      {}};
  auto creatorRows = std::vector<inc_test::EdgeRow>(
      parallelEdges, {{"11", "3", "2012-01-01"}});
  if (extraPersons && !creatorRows.empty())
    creatorRows.back() = {{"11", std::to_string(extraPersons + 3), "2012-01-01"}};
  if (!inc_test::insertEdges(
          mutator, largeLikes,
          {std::vector<inc_test::EdgeRow>(
              parallelEdges, {{"3", "10", "2012-01-01"}})}) ||
      !inc_test::insertEdges(
          mutator, largeCreators, {creatorRows}))
    return 1;
  bool passed = true;
  for (const auto& spec : inc_test::biIndexSpecs()) {
    if (spec.name != "bi5" && spec.name != "bi6")
      continue;
    for (const auto& group : spec.edge_groups) {
      if (!inc_test::cleanupIndex(db, *connection, &spec) ||
          !inc_test::setupIndex(*connection, spec))
        return 1;
      mutator.refresh();
      bool ok = false;
      const auto original = inc_test::snapshot(*connection, spec, ok);
      if (!ok)
        return 1;
      const auto sample =
          inc_test::sampleEdges(db, *connection, group, 100, 42, ok);
      if (!ok || !inc_test::sampleSize(sample))
        return 1;
      const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
      for (int round = 0; round < 2; ++round) {
        if (!inc_test::deleteEdges(mutator, group, sample))
          return 1;
        passed =
            inc_test::bi::validateIndependentCounts(db, spec, "all-deleted") &&
            passed;
        const auto deleted = inc_test::snapshot(*connection, spec, ok);
        if (!ok || !inc_test::cleanupIndex(db, *connection, &spec) ||
            !inc_test::setupIndex(*connection, spec))
          return 1;
        mutator.refresh();
        const auto rebuilt = inc_test::snapshot(*connection, spec, ok);
        passed = ok &&
                 inc_test::compareSnapshots(
                     deleted, rebuilt,
                     spec.name + "/" + group.name + " zero == fresh FILL") &&
                 passed;
        if (!inc_test::insertEdges(mutator, group, sample))
          return 1;
        const auto restored = inc_test::snapshot(*connection, spec, ok);
        passed = ok &&
                 inc_test::compareSnapshots(
                     original, restored,
                     spec.name + "/" + group.name + " restored") &&
                 passed;
        passed =
            inc_test::bi::validateIndependentCounts(db, spec, "restored") &&
            passed;
        passed =
            inc_test::baseEdgeFingerprint(db, group) == fingerprint && passed;
      }
    }
    if (spec.name == "bi6") {
      if (!inc_test::cleanupIndex(db, *connection, &spec) ||
          !inc_test::setupIndex(*connection, spec)) return 1;
      mutator.refresh();
      // Keep the index alive across changing, nonidentical update batches.
      // This exercises neighbor-cache invalidation between both source hops.
      for (int round = 0; round < 3; ++round) {
        for (auto group : spec.edge_groups) {
          for (auto& variant : group.variants) variant.delete_by_properties = true;
          bool ok;
          const auto sample = inc_test::sampleEdges(db, *connection, group, 25 + round * 25, 107 + round, ok);
          if (!ok || !inc_test::deleteEdges(mutator, group, sample) ||
              !inc_test::bi::validateIndependentCounts(db, spec, "alternating-delete") ||
              !inc_test::insertEdges(mutator, group, sample) ||
              !inc_test::bi::validateIndependentCounts(db, spec, "alternating-insert")) return 1;
        }
      }
      auto likes = largeLikes, creators = largeCreators;
      likes.variants[0].delete_by_properties = true;
      creators.variants[0].delete_by_properties = true;
      const inc_test::EdgeSample like{{inc_test::EdgeRow{{"2", "11", "2014-01-01"}}}};
      const inc_test::EdgeSample author{{inc_test::EdgeRow{{"11", "2", "2014-01-01"}}}};
      const inc_test::EdgeSample alternate{{inc_test::EdgeRow{{"11", "1", "2015-01-01"}}}};
      auto check = [&] { return inc_test::bi::validateIndependentCounts(db, spec, "creator-reassignment"); };
      if (!inc_test::insertEdges(mutator, likes, like) || !check() ||
          !inc_test::insertEdges(mutator, creators, author) || !check() ||
          !inc_test::deleteEdges(mutator, likes, like) || !check() ||
          !inc_test::insertEdges(mutator, likes, like) || !check() ||
          !inc_test::deleteEdges(mutator, creators, author) || !check() ||
          !inc_test::insertEdges(mutator, creators, alternate) || !check() ||
          !inc_test::deleteEdges(mutator, likes, like) || !check() ||
          !inc_test::deleteEdges(mutator, creators, alternate) || !check()) return 1;
      const auto person = db.schema().get_vertex_label_id("PERSON");
      const auto post = db.schema().get_vertex_label_id("POST");
      const auto edge = db.schema().get_edge_label_id("LIKES");
      {
        neug::EmbeddedTransaction transaction(db.graph(), fixtureAllocator, nullptr, &db.getFillIndexRegistry());
        if (!transaction.transaction.AddEdge(person, 1, post, 1, edge,
            {neug::Property::from_datetime(neug::DateTime("2016-01-01"))})) return 1;
        if (!check()) return 1;
        transaction.transaction.Abort();
      }
      if (!check() || !inc_test::insertEdges(mutator, likes, like) || !check() ||
          !inc_test::deleteEdges(mutator, likes, like) || !check()) return 1;
      std::cout << "BI6_ALTERNATING_CACHE_ROLLBACK PASS\n";
    }
    if (!inc_test::cleanupIndex(db, *connection, &spec))
      return 1;
  }
  passed = checkRedoReuse(db, *connection, fixtureAllocator) && passed;
  connection.reset();
  db.Close();
  std::cout << "COUNT_BATCH_BOUNDARIES " << (passed ? "PASS" : "FAIL") << '\n';
  return passed ? 0 : 1;
}
