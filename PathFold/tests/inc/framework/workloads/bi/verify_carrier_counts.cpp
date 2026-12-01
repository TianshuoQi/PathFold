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
#include <array>
#include <cstring>
#include <limits>
#include <iostream>
#include <stdexcept>

#include "framework/test_common.h"
#include "framework/workload_specs.h"
#include "framework/workloads/bi/validation.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/transaction/wal/wal.h"

int main(int argc, char** argv) {
  if ((argc < 2 || argc > 4) || std::filesystem::exists(argv[1])) return 2;
  const size_t parallel_edges = argc >= 3 ? std::stoull(argv[2]) : 0;
  const size_t independent_rows = argc == 4 ? std::stoull(argv[3]) : 0;
  try {
    neug::NeugDB db;
    if (!db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false))
      return 1;
    auto connection = db.Connect();
    auto require = [](bool ok, const std::string& message) {
      if (!ok) throw std::runtime_error(message);
    };
    auto query = [&](const std::string& text) {
      require(inc_test::execute(*connection, text), text);
    };
    for (int64_t value : {int64_t{0}, int64_t{-1}, std::numeric_limits<int64_t>::min(),
                          std::numeric_limits<int64_t>::max()}) {
      std::array<char, neug::UpdateEdgePropRedo::kInt64RecordSize> bytes;
      neug::UpdateEdgePropRedo::SerializeInt64(bytes.data(), 1, value, 2, -7, 3, 19, -1, 4, value);
      neug::InArchive canonical;
      neug::UpdateEdgePropRedo::Serialize(canonical, 1, neug::Property::from_int64(value),
          2, neug::Property::from_int64(-7), 3, 19, -1, 4, neug::Property::from_int64(value));
      require(canonical.GetSize() == bytes.size() &&
              std::memcmp(bytes.data(), canonical.GetBuffer(), bytes.size()) == 0,
              "batch WAL encoding differs from canonical scalar records");
      std::array<char, neug::UpdateEdgePropByOccurrenceRedo::kInt64RecordSize> occurrence;
      neug::UpdateEdgePropByOccurrenceRedo::SerializeInt64(
          occurrence.data(), 1, value, 2, -7, 3, 19, 23, 4, value);
      neug::InArchive canonicalOccurrence;
      neug::UpdateEdgePropByOccurrenceRedo::Serialize(canonicalOccurrence,
          {1, neug::Property::from_int64(value), 2, neug::Property::from_int64(-7),
           3, 19, 23}, 4, neug::Property::from_int64(value));
      require(canonicalOccurrence.GetSize() == occurrence.size() &&
              std::memcmp(occurrence.data(), canonicalOccurrence.GetBuffer(), occurrence.size()) == 0,
              "batch WAL encoding differs from canonical occurrence records");
    }
    for (const auto* statement : {
        "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON, creationDate TIMESTAMP)",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO PERSON, creationDate TIMESTAMP)",
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT, creationDate TIMESTAMP)",
        "CREATE REL TABLE LIKES(FROM PERSON TO POST, FROM PERSON TO COMMENT, creationDate TIMESTAMP)",
        "CREATE (:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3}),(:PERSON{id:4}),"
        "(:POST{id:10}),(:POST{id:11}),(:COMMENT{id:20}),(:COMMENT{id:21})",
        "MATCH(a:PERSON),(b:PERSON) WHERE a.id <> b.id CREATE(a)-[:KNOWS]->(b)",
        "MATCH(a:PERSON{id:1}),(b:PERSON{id:2}) CREATE(a)-[:KNOWS]->(b), (a)-[:KNOWS]->(b)",
        "MATCH(a:PERSON{id:1}),(m:POST{id:10}) CREATE(m)-[:HASCREATOR]->(a), (m)-[:HASCREATOR]->(a)",
        "MATCH(a:PERSON{id:2}),(m:POST{id:11}) CREATE(m)-[:HASCREATOR]->(a)",
        "MATCH(a:PERSON{id:2}),(m:COMMENT{id:20}) CREATE(m)-[:HASCREATOR]->(a), (m)-[:HASCREATOR]->(a)",
        "MATCH(a:PERSON{id:3}),(m:COMMENT{id:20}) CREATE(m)-[:HASCREATOR]->(a)",
        "MATCH(a:PERSON{id:3}),(m:COMMENT{id:21}) CREATE(m)-[:HASCREATOR]->(a)",
        "MATCH(c:COMMENT{id:20}),(m:POST{id:10}) CREATE(c)-[:REPLYOF]->(m), (c)-[:REPLYOF]->(m)",
        "MATCH(c:COMMENT{id:21}),(m:COMMENT{id:20}) CREATE(c)-[:REPLYOF]->(m), (c)-[:REPLYOF]->(m)",
        "MATCH(a:PERSON{id:1}),(m:COMMENT{id:20}) CREATE(a)-[:LIKES]->(m), (a)-[:LIKES]->(m)",
        "MATCH(a:PERSON{id:2}),(m:POST{id:10}) CREATE(a)-[:LIKES]->(m), (a)-[:LIKES]->(m)",
        "MATCH(a:PERSON{id:4}),(m:COMMENT{id:21}) CREATE(a)-[:LIKES]->(m)"}) query(statement);
    const auto* spec = inc_test::findIndexSpec("bi14a");
    require(spec != nullptr, "missing BI14 definition");
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db.GetPlanner().get());
    require(planner != nullptr, "missing planner");
    const std::string carrier = "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) ";
    const std::string path = "MATCH(a)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(b) ";
    const std::string projection = "RETURN a.id,b.id,count(m)";
    require(planner->materializedSourceDependencies(carrier + "WITH a,b " + path + projection, 2)
                .carrierCountRel.has_value(), "plain path was not recognized");
    for (const auto& source : {
        carrier + "WITH DISTINCT a,b " + path + projection,
        carrier + "WHERE a.id=1 WITH a,b " + path + projection,
        carrier + "WITH a,b " + path + "WHERE m.id=10 " + projection,
        carrier + "WITH a,b " + path + "RETURN a.id,b.id,count(DISTINCT m)",
        carrier + "WITH a,b " + path + "RETURN a.id,b.id,sum(m.id)",
        carrier + "WITH a,b " + path + projection + " LIMIT 1"})
      require(!planner->materializedSourceDependencies(source, 2).carrierCountRel,
              "unsafe source entered path shortcut: " + source);
    inc_test::DirectMutator mutator(db);
    if (independent_rows) {
      inc_test::EdgeSample creators(2), likes(2), replies(2), carriers(1);
      const auto person = db.schema().get_vertex_label_id("PERSON");
      const auto comment = db.schema().get_vertex_label_id("COMMENT");
      for (size_t i = 0; i < independent_rows; ++i) {
        const int64_t a = 1000000 + 2 * i, b = a + 1, m = a, n = b;
        neug::vid_t unused;
        require(mutator.interface().AddVertex(person, neug::Property::from_int64(a), {}, unused) &&
                mutator.interface().AddVertex(person, neug::Property::from_int64(b), {}, unused) &&
                mutator.interface().AddVertex(comment, neug::Property::from_int64(m), {}, unused) &&
                mutator.interface().AddVertex(comment, neug::Property::from_int64(n), {}, unused), "distinct target vertices");
        creators[0].push_back({{std::to_string(m), std::to_string(b), "2012-01-01"}});
        creators[0].push_back({{std::to_string(n), std::to_string(a), "2012-01-01"}});
        likes[0].push_back({{std::to_string(a), std::to_string(m), "2012-01-01"}});
        replies[0].push_back({{std::to_string(n), std::to_string(m), "2012-01-01"}});
        carriers[0].push_back({{std::to_string(a), std::to_string(b), "2012-01-01"}});
      }
      require(inc_test::insertEdges(mutator, spec->edge_groups[0], creators) &&
              inc_test::insertEdges(mutator, spec->edge_groups[1], replies) &&
              inc_test::insertEdges(mutator, spec->edge_groups[2], likes) &&
              inc_test::insertEdges(mutator, spec->edge_groups[3], carriers), "distinct target fixture");
    }
    if (parallel_edges) {
      inc_test::EdgeSample replies(2), likes(2);
      replies[1].assign(parallel_edges, inc_test::EdgeRow{{"21", "11", "2012-01-01"}});
      likes[1].assign(parallel_edges, inc_test::EdgeRow{{"4", "11", "2012-01-01"}});
      require(inc_test::insertEdges(mutator, spec->edge_groups[1], replies) &&
              inc_test::insertEdges(mutator, spec->edge_groups[2], likes), "parallel fixture");
    }
    auto erase_sample = [&](const inc_test::EdgeGroup& group,
                            const inc_test::EdgeSample& samples) {
      for (size_t variant = 0; variant < group.variants.size(); ++variant) {
        const auto& definition = group.variants[variant];
        const auto src = db.schema().get_vertex_label_id(definition.source_label);
        const auto dst = db.schema().get_vertex_label_id(definition.destination_label);
        const auto rel = db.schema().get_edge_label_id(definition.edge_label);
        const auto outgoing = db.graph().GetGenericOutgoingGraphView(src, dst, rel, 0);
        const auto incoming = db.graph().GetGenericIncomingGraphView(dst, src, rel, 0);
        std::set<std::pair<neug::vid_t, int32_t>> selected;
        std::vector<std::pair<neug::vid_t, int32_t>> oe, ie;
        for (const auto& row : samples[variant]) {
          neug::vid_t a, b;
          require(db.graph().get_lid(src, neug::Property::from_int64(std::stoll(row.values[0])), a, 0) &&
                  db.graph().get_lid(dst, neug::Property::from_int64(std::stoll(row.values[1])), b, 0), "resolve endpoints");
          const auto adjacent = outgoing.get_edges(a);
          bool found = false;
          for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
            if (edge.get_vertex() != b || !selected.emplace(a, edge.get_offset()).second) continue;
            oe.emplace_back(a, edge.get_offset());
            neug::execution::EdgeRecord record;
            record.src = a;
            record.dst = b;
            record.dir = neug::execution::Direction::kOut;
            record.prop = edge.get_data_ptr();
            ie.emplace_back(b, neug::record_to_csr_offset_pair(outgoing, incoming,
                record, db.schema().get_edge_properties(src, dst, rel)).second);
            found = true;
            break;
          }
          require(found, "sample physical edge missing");
        }
        require(mutator.interface().BatchDeleteEdges(src, dst, rel, oe, ie).ok(), "physical deletion");
      }
    };
    for (const auto& group : spec->edge_groups) {
      for (int percent : {50, 100}) {
        require(inc_test::cleanupIndex(db, *connection, spec) &&
                inc_test::setupIndex(*connection, *spec), "setup");
        mutator.refresh();
        require(inc_test::bi::validateIndependentCounts(db, *spec, "initial"), "initial oracle");
        bool ok = false;
        const auto initial = inc_test::snapshot(*connection, *spec, ok);
        require(ok, "initial snapshot");
        const auto samples = inc_test::sampleEdges(db, *connection, group, percent, 42, ok);
        require(ok && inc_test::sampleSize(samples), "sample");
        const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
        for (int round = 0; round < 2; ++round) {
          if (percent == 100) require(inc_test::deleteEdges(mutator, group, samples), "whole-table batch deletion");
          else erase_sample(group, samples);
          require(inc_test::bi::validateIndependentCounts(db, *spec, "deleted"), "deleted oracle");
          const auto deleted = inc_test::snapshot(*connection, *spec, ok);
          require(ok, "deleted snapshot");
          require(inc_test::cleanupIndex(db, *connection, spec) &&
                  inc_test::setupIndex(*connection, *spec), "rebuild");
          mutator.refresh();
          const auto rebuilt = inc_test::snapshot(*connection, *spec, ok);
          require(ok && inc_test::compareSnapshots(deleted, rebuilt, group.name + " fresh FILL"), "rebuild mismatch");
          require(inc_test::insertEdges(mutator, group, samples), "insert");
          require(inc_test::bi::validateIndependentCounts(db, *spec, "restored"), "restored oracle");
          const auto restored = inc_test::snapshot(*connection, *spec, ok);
          require(ok && inc_test::compareSnapshots(initial, restored, group.name + " restored"), "restore mismatch");
          require(inc_test::baseEdgeFingerprint(db, group) == fingerprint, "base edge identity changed");
        }
      }
    }
    // A source-pipeline fallback consumes its pending delta. Re-enabling the
    // optimized path must not apply or cancel an already published batch.
    {
      bool ok = false;
      const auto before = inc_test::snapshot(*connection, *spec, ok);
      require(ok, "fallback snapshot");
      const auto& group = spec->edge_groups[2];
      const auto sample = inc_test::sampleEdges(db, *connection, group, 50, 42, ok);
      require(ok, "fallback sample");
      setenv("NEUG_DISABLE_CARRIER_PATH_COUNT", "1", 1);
      erase_sample(group, sample);
      unsetenv("NEUG_DISABLE_CARRIER_PATH_COUNT");
      require(inc_test::insertEdges(mutator, group, sample), "optimized insert after fallback");
      const auto after = inc_test::snapshot(*connection, *spec, ok);
      require(ok && inc_test::compareSnapshots(before, after, "fallback to delta transition"), "stale pending delta");
      require(inc_test::bi::validateIndependentCounts(db, *spec, "fallback-restored"), "fallback oracle");
    }
    // A failure after materialized writes must roll back the base edge and
    // every batched count/row-presence write in the same transaction.
    bool ok = false;
    const auto before_failure = inc_test::snapshot(*connection, *spec, ok);
    require(ok, "failure snapshot");
    const std::string insert_query = independent_rows
        ? "MATCH(a:PERSON)-[:KNOWS]->(b:PERSON)<-[:HASCREATOR]-(m:COMMENT) "
          "WHERE a.id>=1000000 CREATE(a)-[:LIKES]->(m)"
        : "MATCH(a:PERSON{id:1}),(m:POST{id:11}) CREATE(a)-[:LIKES]->(m)";
    setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1);
    const auto failed = connection->Query(insert_query);
    unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
    require(!failed, "injected maintenance failure was not propagated");
    require(failed.error().ToString().find("Injected source refresh failure") != std::string::npos,
            "query failed before the injected writeback failure");
    const auto after_failure = inc_test::snapshot(*connection, *spec, ok);
    require(ok && inc_test::compareSnapshots(before_failure, after_failure, "batch rollback"),
            "batch rollback mismatch");
    require(inc_test::bi::validateIndependentCounts(db, *spec, "rollback"), "rollback oracle");
    setenv("NEUG_TEST_FAIL_CARRIER_DELTA_AFTER_ENUM", "1", 1);
    const auto failed_collect = connection->Query(insert_query);
    unsetenv("NEUG_TEST_FAIL_CARRIER_DELTA_AFTER_ENUM");
    require(!failed_collect && failed_collect.error().ToString().find("Injected carrier delta failure") != std::string::npos,
            "collection failure was not reached");
    const auto after_collect = inc_test::snapshot(*connection, *spec, ok);
    require(ok && inc_test::compareSnapshots(before_failure, after_collect, "collection rollback"), "collection rollback mismatch");
    query(insert_query);
    require(inc_test::bi::validateIndependentCounts(db, *spec, "scratch-reused"), "dirty scratch reused after failure");
    connection.reset();
    db.Close();
    std::cout << "CARRIER_COUNT_BOUNDARIES PASS\n";
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
