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
#include <functional>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "framework/test_common.h"
#include "neug/storages/loader/loader_utils.h"
#include "neug/transaction/embedded_transaction.h"

namespace {

void require(bool ok, const std::string& what) {
  if (!ok) throw std::runtime_error(what);
}

// The outer supplier keeps one RefreshSourceAfterMutation scope open while two
// nested physical batches notify the same source indexes.
class NestedBatches : public neug::IRecordBatchSupplier {
 public:
  explicit NestedBatches(std::function<void()> run) : run_(std::move(run)) {}
  std::shared_ptr<arrow::RecordBatch> GetNextBatch() override {
    if (run_) {
      auto run = std::move(run_);
      run();
    }
    return nullptr;
  }

 private:
  std::function<void()> run_;
};

}  // namespace

int main(int argc, char** argv) {
  if (argc != 2 || std::filesystem::exists(argv[1])) return 2;
  try {
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false,
                    true, false, false), "Open failed");
    auto connection = db.Connect();
    auto query = [&](const std::string& text) {
      require(inc_test::execute(*connection, text), text);
    };
    for (const auto* statement : {
             "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
             "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
             "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
             "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
             "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON)",
             "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO POST)",
             "CREATE (:PERSON{id:1}),(:PERSON{id:2}),(:COMMENT{id:20}),(:POST{id:10})",
             "MATCH (c:COMMENT{id:20}),(p:PERSON{id:1}) CREATE (c)-[:HASCREATOR]->(p)",
             "MATCH (m:POST{id:10}),(p:PERSON{id:2}) CREATE (m)-[:HASCREATOR]->(p)",
             "MATCH (c:COMMENT{id:20}),(m:POST{id:10}) CREATE (c)-[:REPLYOF]->(m)",
             "ALTER TABLE KNOWS ADD bi14_case1_fwd INT64 DEFAULT 0",
             "ALTER TABLE KNOWS ADD bi14_case2_rev INT64 DEFAULT 0"})
      query(statement);

    const std::string first_fill =
        "FILL KNOWS(bi14_case1_fwd) FROM ("
        "MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON) WITH pA,pB "
        "MATCH (pA)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)"
        "-[:HASCREATOR]->(pB) RETURN pA.id,pB.id,count(c) AS cnt)";
    const std::string second_fill =
        "FILL KNOWS(bi14_case2_rev) FROM ("
        "MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON) WITH pA,pB "
        "MATCH (pB)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)"
        "-[:HASCREATOR]->(pA) RETURN pA.id,pB.id,count(m) AS cnt)";
    query(first_fill);
    query(second_fill);

    const auto person = db.schema().get_vertex_label_id("PERSON");
    const auto knows = db.schema().get_edge_label_id("KNOWS");
    const auto types = db.schema().get_edge_properties(person, person, knows);
    std::vector<neug::Property> defaults;
    for (const auto& type : types)
      defaults.push_back(neug::get_default_value(type.id()));
    using Edge = std::tuple<neug::vid_t, neug::vid_t,
                            std::vector<neug::Property>>;
    const std::vector<Edge> batch(4096, Edge{0, 1, defaults});
    neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
    // FILL was installed on an empty carrier table. Prime both registered
    // source runtimes before measuring the two notification batches.
    {
      neug::EmbeddedTransaction warm(
          db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
      db.getFillIndexRegistry().RefreshSourceQueries(
          db.graph(), warm.transaction.timestamp(), allocator,
          &warm.transaction, true);
      require(warm.transaction.Commit(), "Source runtime initialization failed");
    }
    neug::EmbeddedTransaction embedded(
        db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
    auto& transaction = embedded.transaction;
    auto& registry = db.getFillIndexRegistry();
    registry.ResetMaintenanceTiming();
    auto nested = std::make_shared<NestedBatches>([&] {
      require(transaction.BatchAddEdges(person, person, knows, batch).ok(),
              "First nested KNOWS batch failed");
      require(transaction.BatchAddEdges(person, person, knows, batch).ok(),
              "Second nested KNOWS batch failed");
    });
    require(transaction.BatchAddEdges(person, person, knows, nested).ok(),
            "Outer KNOWS batch scope failed");
    require(registry.GetMaintenanceTiming("KNOWS(bi14_case1_fwd)")
                .source_full_refreshes == 0,
            "Second batch must refresh mirror keys without a full source scan");
    require(transaction.Commit(), "Commit failed");

    const inc_test::IndexSpec spec{
        "mirror_batches",
        {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
         "RETURN a.id,b.id,e.bi14_case1_fwd,e.bi14_case2_rev"},
        {}};
    bool ok = false;
    const auto incremental = inc_test::snapshot(*connection, spec, ok);
    require(ok && incremental.size() == 8192, "Incremental snapshot failed");
    require(inc_test::cleanupIndex(db, *connection), "Drop FILL indexes failed");
    query(first_fill);
    query(second_fill);
    const auto rebuilt = inc_test::snapshot(*connection, spec, ok);
    require(ok, "Fresh FILL snapshot failed");
    require(inc_test::compareSnapshots(incremental, rebuilt, "BI14 mirror batches"),
            "Incremental and fresh FILL differ");
    require(inc_test::cleanupIndex(db, *connection), "Final cleanup failed");
    std::cout << "BI14_MIRROR_MULTI_BATCH PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "BI14_MIRROR_MULTI_BATCH FAIL: " << error.what() << '\n';
    return 1;
  }
}
