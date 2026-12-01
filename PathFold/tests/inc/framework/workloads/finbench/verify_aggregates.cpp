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
#include <stdexcept>

#include "framework/test_common.h"
#include "framework/workloads/finbench/validation.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/compiler/planner/gopt_planner.h"

// Optional third argument leaves a base-only fixture for session benchmarks.
int main(int argc, char** argv) {
  if (argc < 2 || argc > 4 || std::filesystem::exists(argv[1])) return 2;
  try {
    auto require = [](bool ok, const std::string& message) {
      if (!ok) throw std::runtime_error(message);
    };
    auto scalarRow = [](int64_t id, const std::string& amount) {
      const auto key = std::to_string(id);
      return std::vector<std::string>{"0:" + std::to_string(neug::Array::kInt64Array) +
          ":V" + std::to_string(key.size()) + ":" + key + ";" +
          std::to_string(neug::Array::kDoubleArray) + ":V" +
          std::to_string(amount.size()) + ":" + amount + ";"};
    };
    const auto reference = scalarRow(1, "12983935.84");
    require(inc_test::finbench::compareAggregateSnapshots(reference,
        scalarRow(1, "12983935.839999998"), "roundoff-control"), "roundoff rejected");
    require(!inc_test::finbench::compareAggregateSnapshots(reference,
        scalarRow(1, "12983935.85"), "negative-amount-control"), "amount error accepted");
    require(!inc_test::finbench::compareAggregateSnapshots(reference,
        scalarRow(2, "12983935.84"), "negative-key-control"), "key error accepted");
    const size_t size = argc >= 3 ? std::stoull(argv[2]) : 32;
    require(size >= 16, "fixture needs at least 16 accounts");
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false), "open");
    auto connection = db.Connect();
    for (const auto* ddl : {
        "CREATE NODE TABLE Account(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Loan(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE AccountTransferAccount(FROM Account TO Account, amount DOUBLE, timestamp TIMESTAMP, orderNum INT64, comment STRING, payType STRING, goodsType STRING)",
        "CREATE REL TABLE AccountWithdrawAccount(FROM Account TO Account, amount DOUBLE, timestamp TIMESTAMP)",
        "CREATE REL TABLE LoanDepositAccount(FROM Loan TO Account, amount DOUBLE, timestamp TIMESTAMP)",
        "CREATE REL TABLE AccountRepayLoan(FROM Account TO Loan, amount DOUBLE, timestamp TIMESTAMP)"})
      require(inc_test::execute(*connection, ddl), ddl);
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db.GetPlanner().get());
    require(planner != nullptr, "source planner");
    const std::string match = "MATCH(a:Account)-[e:AccountTransferAccount]->(b:Account) ";
    require(planner->materializedSourceDependencies(match +
        "WHERE e.amount>0.0 AND e.timestamp>TIMESTAMP('2022-01-01') "
        "RETURN b.id,count(e),sum(e.amount)", 1).partitionedNodeAggregate,
        "filtered SUM must support independent key partitions");
    for (const auto& suffix : {"RETURN b.id,count(e)",
          "RETURN b.id,count(DISTINCT e),sum(e.amount)",
          "RETURN b.id,count(e),sum(e.amount) LIMIT 1",
          "RETURN b.id,count(e),sum(e.amount) ORDER BY b.id",
          "WITH a,b,e RETURN b.id,count(e),sum(e.amount)",
          "RETURN b.id,count(e),sum(e.amount+1.0)"})
      require(!planner->materializedSourceDependencies(match + suffix, 1).partitionedNodeAggregate,
              "unsupported source entered parallel partitions");
    inc_test::DirectMutator mutator(db);
    const auto account = db.schema().get_vertex_label_id("Account");
    const auto loan = db.schema().get_vertex_label_id("Loan");
    for (size_t i = 0; i <= size; ++i) {
      neug::vid_t unused;
      require(mutator.interface().AddVertex(account, neug::Property::from_int64(i), {}, unused), "account");
      require(mutator.interface().AddVertex(loan, neug::Property::from_int64(i), {}, unused), "loan");
    }
    inc_test::EdgeSample transfers(1), withdrawals(1), deposits(1), repays(1);
    for (size_t i = 0; i < size; ++i) {
      const auto src = std::to_string(i), dst = std::to_string((i + 1) % size);
      const char* date = i % 11 == 0 ? "2021-07-23 06:10:16.747" :
                         i % 11 == 1 ? "2022-11-29 02:52:22.640" :
                         i % 11 == 2 ? "2020-01-01" : "2022-01-01";
      const char* amount = i % 7 == 0 ? "-1.5" : i % 7 == 1 ? "0" : "10.25";
      transfers[0].push_back({{src, dst, amount, date, std::to_string(i), "memo,;保留", "card", "goods"}});
      // Different-property parallel edges expose endpoint-only deletion.
      transfers[0].push_back({{src, dst, "0.125", "2022-02-01", std::to_string(i + size), "parallel", "cash", "food"}});
      if (argc != 4 && i % 13 == 3) transfers[0].push_back(transfers[0].back());
      withdrawals[0].push_back({{src, src, amount, date}});
      deposits[0].push_back({{src, dst, "16.5", date}});
      deposits[0].push_back({{src, dst, "2.25", "2022-01-01"}});
      repays[0].push_back({{dst, src, "4.125", "2022-01-01"}});
      repays[0].push_back({{dst, src, "1.5", date}});
    }
    const auto* six = inc_test::findIndexSpec("finbench_tcr6");
    const auto* seven = inc_test::findIndexSpec("finbench_tcr7");
    const auto* nine = inc_test::findIndexSpec("finbench_tcr9");
    require(inc_test::insertEdges(mutator, six->edge_groups[0], transfers), "transfers");
    require(inc_test::insertEdges(mutator, seven->edge_groups[1], withdrawals), "withdrawals");
    require(inc_test::insertEdges(mutator, nine->edge_groups[0], deposits), "deposits");
    require(inc_test::insertEdges(mutator, nine->edge_groups[1], repays), "repays");
    if (argc != 4) {
      for (const auto* spec : {six, seven, nine}) {
        for (const auto& group : spec->edge_groups) {
          for (const int percentage : {50, 100}) {
            require(inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "setup");
            mutator.refresh();
            require(inc_test::validateMaintenanceSubscriptions(db, group), "subscription");
            require(inc_test::finbench::validateAggregates(db, *spec, "initial"), "initial oracle");
            bool ok;
            const auto initial = inc_test::snapshot(*connection, *spec, ok);
            require(ok, "snapshot");
            const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
            const auto sample = inc_test::sampleEdges(db, *connection, group, percentage, 42, ok);
            require(ok, "sample");
            for (int round = 0; round < 2; ++round) {
              db.getFillIndexRegistry().ResetMaintenanceTiming();
              require(inc_test::deleteEdges(mutator, group, sample), "delete");
              for (const auto& target : group.fill_targets)
                require(db.getFillIndexRegistry().GetMaintenanceTiming(target).delete_events == 1,
                        "physical deletion must send one batch notification");
              require(inc_test::finbench::validateAggregates(db, *spec, "deleted"), "delete oracle");
              const auto deleted = inc_test::snapshot(*connection, *spec, ok);
              require(ok && inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "rebuild");
              mutator.refresh();
              const auto rebuilt = inc_test::snapshot(*connection, *spec, ok);
              require(ok && inc_test::compareSnapshots(deleted, rebuilt, "deleted == rebuilt"), "rebuild mismatch");
              require(inc_test::insertEdges(mutator, group, sample), "insert");
              require(inc_test::finbench::validateAggregates(db, *spec, "restored"), "insert oracle");
              const auto restored = inc_test::snapshot(*connection, *spec, ok);
              require(ok && inc_test::compareSnapshots(initial, restored, "restored"), "restore mismatch");
              require(fingerprint == inc_test::baseEdgeFingerprint(db, group), "base properties changed");
            }
          }
        }
        // Invalid batches must not publish partial mutations. A failure
        // after source writes must restore both base edges and aggregates.
        const auto& group = six->edge_groups[0];
        const auto rel = db.schema().get_edge_label_id("AccountTransferAccount");
        const auto adjacent = db.graph().GetGenericOutgoingGraphView(account, account, rel, 0).get_edges(3);
        const auto edge = adjacent.begin();
        std::vector<std::pair<neug::vid_t, int32_t>> outgoing{{3, edge.get_offset()}};
        std::vector<std::pair<neug::vid_t, int32_t>> incoming{{edge.get_vertex(), -1}};
        if (size >= 16384) {
          outgoing.clear(); incoming.clear();
          const auto view = db.graph().GetGenericOutgoingGraphView(account, account, rel, 0);
          db.graph().GetVertexSet(account, 0).foreach_vertex([&](neug::vid_t source) {
            const auto edges = view.get_edges(source);
            const auto first = edges.begin();
            if (first == edges.end()) return;
            outgoing.emplace_back(source, first.get_offset());
            incoming.emplace_back(first.get_vertex(), -1);
          });
        }
        const auto base = inc_test::baseEdgeFingerprint(db, group);
        bool ok;
        const auto before = inc_test::snapshot(*connection, *spec, ok);
        require(ok, "rollback snapshot");
        require(!mutator.interface().BatchDeleteEdges(account, account, rel,
                    {outgoing[0], outgoing[0]}, {incoming[0], incoming[0]}).ok(), "duplicate offsets accepted");
        bool invalid_failed = false;
        try {
          mutator.interface().BatchDeleteEdges(account, account, rel,
              {outgoing[0], {3, std::numeric_limits<int32_t>::max()}}, {incoming[0], incoming[0]});
        } catch (const std::exception&) { invalid_failed = true; }
        require(invalid_failed && base == inc_test::baseEdgeFingerprint(db, group),
                "invalid later offset changed the batch");
        neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
        {
          neug::EmbeddedTransaction txn(db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
          require(txn.transaction.BatchDeleteEdges(account, account, rel, outgoing, incoming).ok(), "abort delete");
          txn.transaction.Abort();
        }
        {
          neug::EmbeddedTransaction txn(db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
          setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1);
          bool failed = false;
          try { txn.transaction.BatchDeleteEdges(account, account, rel, outgoing, incoming); }
          catch (const std::exception& error) {
            failed = std::string(error.what()).find("Injected source refresh failure") != std::string::npos;
          }
          unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
          txn.transaction.Abort();
          require(failed, "missing source failure injection");
        }
        require(base == inc_test::baseEdgeFingerprint(db, group), "rollback base fingerprint");
        const auto after = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(before, after, "batch rollback"), "rollback mismatch");
        require(inc_test::finbench::validateAggregates(db, *spec, "rollback"), "rollback oracle");
        std::cout << "PHYSICAL_BATCH_ROLLBACK PASS index=" << spec->name
                  << " edges=" << outgoing.size() << '\n';
        require(inc_test::cleanupIndex(db, *connection, spec), "cleanup");
      }
    }
    connection->Close();
    connection.reset();
    if (argc == 4) db.CreateFinalCheckpoint();
    db.Close();
    std::cout << "FINBENCH_AGGREGATES PASS accounts=" << size << '\n';
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FINBENCH_AGGREGATES FAIL " << error.what() << '\n';
    return 1;
  }
}
