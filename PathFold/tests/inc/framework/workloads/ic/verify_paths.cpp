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
#include <set>
#include <stdexcept>

#include "framework/test_common.h"
#include "framework/workload_specs.h"
#include "framework/workloads/ic/validation.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/storages/csr/generic_view_utils.h"

int main(int argc, char** argv) {
  if ((argc != 2 && argc != 3) || std::filesystem::exists(argv[1])) return 2;
  const size_t independent_rows = argc == 3 ? std::stoull(argv[2]) : 0;
  try {
    auto require = [](bool ok, const std::string& message) {
      if (!ok) throw std::runtime_error(message);
    };
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false), "open");
    auto connection = db.Connect();
    auto query = [&](const std::string& text) { require(inc_test::execute(*connection, text), text); };
    for (const auto* statement : {
        "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE FORUM(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO PERSON, creationDate TIMESTAMP)",
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT)",
        "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)",
        "CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON, joinDate TIMESTAMP)",
        "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON, creationDate TIMESTAMP)",
        "CREATE (:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3}),(:PERSON{id:4}),"
        "(:FORUM{id:1}),(:FORUM{id:2}),(:POST{id:10}),(:POST{id:11}),"
        "(:COMMENT{id:20}),(:COMMENT{id:21}),(:COMMENT{id:22})",
        "MATCH(a:PERSON),(b:PERSON) WHERE a.id<>b.id CREATE(a)-[:KNOWS]->(b)",
        "MATCH(a:PERSON{id:1}),(b:PERSON{id:2}) CREATE(a)-[:KNOWS]->(b),(a)-[:KNOWS]->(b)",
        "MATCH(f:FORUM),(p:PERSON) CREATE(f)-[:HASMEMBER]->(p)",
        "MATCH(f:FORUM{id:1}),(m:POST{id:10}) CREATE(f)-[:CONTAINEROF]->(m),(f)-[:CONTAINEROF]->(m)",
        "MATCH(f:FORUM{id:2}),(m:POST{id:11}) CREATE(f)-[:CONTAINEROF]->(m)",
        "MATCH(m:POST{id:10}),(p:PERSON{id:1}) CREATE(m)-[:HASCREATOR]->(p),(m)-[:HASCREATOR]->(p)",
        "MATCH(m:POST{id:11}),(p:PERSON{id:4}) CREATE(m)-[:HASCREATOR]->(p)",
        "MATCH(m:COMMENT{id:20}),(p:PERSON{id:2}) CREATE(m)-[:HASCREATOR]->(p),(m)-[:HASCREATOR]->(p)",
        "MATCH(m:COMMENT{id:21}),(p:PERSON{id:3}) CREATE(m)-[:HASCREATOR]->(p)",
        "MATCH(m:COMMENT{id:22}),(p:PERSON{id:2}) CREATE(m)-[:HASCREATOR]->(p)",
        "MATCH(c:COMMENT{id:20}),(m:POST{id:10}) CREATE(c)-[:REPLYOF]->(m),(c)-[:REPLYOF]->(m)",
        "MATCH(c:COMMENT{id:21}),(m:COMMENT{id:20}) CREATE(c)-[:REPLYOF]->(m),(c)-[:REPLYOF]->(m)",
        "MATCH(c:COMMENT{id:22}),(m:COMMENT{id:21}) CREATE(c)-[:REPLYOF]->(m)"}) query(statement);
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db.GetPlanner().get());
    require(planner != nullptr, "planner");
    const std::string prefix = "MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) WITH a,b "
        "MATCH(a)<-[:HASCREATOR]-(m:COMMENT:POST)-[:REPLYOF]-(n:COMMENT:POST)-[:HASCREATOR]->(b) ";
    for (const auto& expression : {"sum(m.id)", "sum(CASE label(m) WHEN 'POST' THEN 0.0 ELSE 0.5 END)",
                                    "sum(CASE label(m) WHEN 'POST' THEN 0.1 ELSE 0.5 END)"})
      require(!planner->materializedSourceDependencies(prefix + "RETURN a.id,b.id," + expression, 2).carrierCountRel,
              "unsupported SUM entered exact path");
    const auto proof = planner->materializedSourceDependencies(prefix +
        "RETURN a.id,b.id,sum(CASE label(m) WHEN 'POST' THEN 2.0 ELSE 0.25 END)", 2);
    require(proof.carrierCountRel && !proof.carrierWeights.empty() && proof.carrierWeightUnit == 0.25,
            "label weights must follow the expression");
    inc_test::DirectMutator mutator(db);
    if (independent_rows) {
      const auto* spec = inc_test::findIndexSpec("ic_ic5");
      const auto forum = db.schema().get_vertex_label_id("FORUM");
      const auto person = db.schema().get_vertex_label_id("PERSON");
      const auto post = db.schema().get_vertex_label_id("POST");
      inc_test::EdgeSample creators(2), containers(1), members(1);
      for (size_t i = 0; i < independent_rows; ++i) {
        const int64_t id = 1000000 + i;
        const auto text = std::to_string(id);
        neug::vid_t unused;
        for (auto label : {forum, person, post})
          require(mutator.interface().AddVertex(label, neug::Property::from_int64(id), {}, unused),
                  "large fixture vertex");
        creators[1].push_back({{text, text, "2012-01-01"}});
        members[0].push_back({{text, text, "2012-01-01"}});
        // Duplicate carriers on zero groups are legal. Parallel workers
        // must own both physical edges, including whole-table removal.
        if (i % 5 == 0) members[0].push_back({{text, text, "2012-01-01"}});
        else containers[0].push_back({{text, text}});
      }
      require(inc_test::insertEdges(mutator, spec->edge_groups[0], creators) &&
              inc_test::insertEdges(mutator, spec->edge_groups[1], containers) &&
              inc_test::insertEdges(mutator, spec->edge_groups[2], members), "large fixture edges");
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
    for (const auto* name : {"ic_ic5", "ic_ic14"}) {
      const auto* spec = inc_test::findIndexSpec(name);
      require(spec != nullptr, "spec");
      for (const auto& group : spec->edge_groups) {
        for (int percent : {50, 100}) {
          require(inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "setup");
          mutator.refresh();
          require(inc_test::ic::validateIndependentCounts(db, *spec, "initial"), "initial oracle");
          bool ok = false;
          const auto initial = inc_test::snapshot(*connection, *spec, ok);
          require(ok, "snapshot");
          const auto sample = inc_test::sampleEdges(db, *connection, group, percent, 42, ok);
          require(ok && inc_test::sampleSize(sample), "sample");
          const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
          for (int round = 0; round < 2; ++round) {
            erase_sample(group, sample);
            require(inc_test::ic::validateIndependentCounts(db, *spec, "deleted"), "deleted oracle");
            const auto deleted = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "rebuild");
            mutator.refresh();
            const auto rebuilt = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::compareSnapshots(deleted, rebuilt, group.name + " fresh FILL"), "FILL mismatch");
            require(inc_test::insertEdges(mutator, group, sample), "restore");
            require(inc_test::ic::validateIndependentCounts(db, *spec, "restored"), "restored oracle");
            const auto restored = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::compareSnapshots(initial, restored, group.name + " restored"), "restore mismatch");
            require(inc_test::baseEdgeFingerprint(db, group) == fingerprint, "base edges changed");
          }
        }
      }
      bool ok = false;
      const auto before = inc_test::snapshot(*connection, *spec, ok);
      require(ok, "rollback snapshot");
      if (std::string(name) == "ic_ic5") {
        if (independent_rows) {
          const auto& group = spec->edge_groups[2];
          const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
          auto sample = inc_test::sampleEdges(db, *connection, group, 100, 42, ok);
          require(ok, "new-key fallback sample");
          erase_sample(group, sample);
          const inc_test::EdgeRow extra{{"1", "1000000", "2012-01-01"}};
          sample[0].push_back(extra);
          // A single unseen pair must decline the parallel update before
          // changing any known slots, otherwise the serial retry doubles them.
          require(inc_test::insertEdges(mutator, group, sample), "mixed known/new carrier batch");
          erase_sample(group, inc_test::EdgeSample{{extra}});
          const auto restored = inc_test::snapshot(*connection, *spec, ok);
          require(ok && inc_test::compareSnapshots(before, restored, "known/new batch fallback"), "fallback snapshot");
          require(inc_test::baseEdgeFingerprint(db, group) == fingerprint, "fallback base identity");
          require(inc_test::ic::validateIndependentCounts(db, *spec, "new-key-fallback"), "fallback oracle");
        }
        const auto duplicate = connection->Query(
            "MATCH(f:FORUM{id:1}),(p:PERSON{id:1}) CREATE(f)-[:HASMEMBER]->(p)");
        require(!duplicate && duplicate.error().ToString().find("one source row") != std::string::npos,
                "grouped carrier must reject duplicate source keys");
        const auto after = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(before, after, "duplicate rollback"), "duplicate rollback");
        if (independent_rows) {
          setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1);
          const auto failed = connection->Query(
              "MATCH(f:FORUM)-[:HASMEMBER]->(p:PERSON) "
              "WHERE f.id>=1000000 AND f.id % 5 = 0 CREATE(f)-[:HASMEMBER]->(p)");
          unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
          require(!failed && failed.error().ToString().find("Injected source refresh failure") != std::string::npos,
                  "parallel carrier rollback injection");
          const auto restored = inc_test::snapshot(*connection, *spec, ok);
          require(ok && inc_test::compareSnapshots(before, restored, "parallel carrier rollback"), "parallel rollback");
        }
      }
      const auto insert = std::string(name) == "ic_ic5"
          ? "MATCH(f:FORUM{id:1}),(m:POST{id:10}) CREATE(f)-[:CONTAINEROF]->(m)"
          : "MATCH(c:COMMENT{id:21}),(m:POST{id:10}) CREATE(c)-[:REPLYOF]->(m)";
      for (const auto* failure : {"NEUG_TEST_FAIL_SOURCE_REFRESH", "NEUG_TEST_FAIL_CARRIER_DELTA_AFTER_ENUM"}) {
        setenv(failure, "1", 1);
        const auto failed = connection->Query(insert);
        unsetenv(failure);
        require(!failed && failed.error().ToString().find("Injected") != std::string::npos, "failure injection");
        const auto after = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(before, after, "rollback"), "rollback mismatch");
        require(inc_test::ic::validateIndependentCounts(db, *spec, "rollback"), "rollback oracle");
        // A full source refresh after rollback must also invalidate any
        // carrier-independent counts, before a carrier insertion reads them.
        const auto& carrier = spec->edge_groups[std::string(name) == "ic_ic5" ? 2 : 0];
        const auto sample = inc_test::sampleEdges(db, *connection, carrier, 50, 42, ok);
        require(ok, "post-rollback carrier sample");
        erase_sample(carrier, sample);
        require(inc_test::insertEdges(mutator, carrier, sample), "post-rollback cache reuse");
        const auto reused = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(before, reused, "rollback then carrier refresh"), "stale cache after rollback");
      }
      query(insert);
      require(inc_test::ic::validateIndependentCounts(db, *spec, "scratch-reused"), "scratch reuse");
      require(inc_test::cleanupIndex(db, *connection, spec), "cleanup");
      mutator.refresh();
    }
    // Exercise asymmetric label weights, not just the IC14 constants. A
    // source-pipeline refresh must also consume pending weighted deltas.
    {
      const auto* base = inc_test::findIndexSpec("ic_ic14");
      inc_test::IndexSpec custom{"weighted-probe",
          {"MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id,b.id,k.weightProbe"}, {}, {}};
      const std::string fill = "FILL KNOWS(weightProbe) FROM (" + prefix +
          "RETURN a.id,b.id,sum(CASE label(m) WHEN 'POST' THEN 2.0 ELSE 0.25 END))";
      query("ALTER TABLE KNOWS ADD weightProbe DOUBLE DEFAULT 0.0");
      query(fill);
      mutator.refresh();
      bool ok = false;
      const auto initial = inc_test::snapshot(*connection, custom, ok);
      require(ok, "weighted initial snapshot");
      auto carriers = base->edge_groups[0];
      carriers.variants[0].property_defaults["weightProbe"] = "0";
      const auto carrier_sample = inc_test::sampleEdges(db, *connection, carriers, 50, 42, ok);
      require(ok, "weighted carrier sample");
      erase_sample(carriers, carrier_sample);
      require(inc_test::insertEdges(mutator, carriers, carrier_sample), "weighted carrier restore");
      const auto carrier_restored = inc_test::snapshot(*connection, custom, ok);
      require(ok && inc_test::compareSnapshots(initial, carrier_restored, "asymmetric carrier weights"),
              "carrier traversal changed label bindings");
      const auto& group = base->edge_groups[2];
      const auto sample = inc_test::sampleEdges(db, *connection, group, 50, 42, ok);
      require(ok, "weighted sample");
      setenv("NEUG_DISABLE_CARRIER_PATH_COUNT", "1", 1);
      erase_sample(group, sample);
      unsetenv("NEUG_DISABLE_CARRIER_PATH_COUNT");
      const auto deleted = inc_test::snapshot(*connection, custom, ok);
      require(ok, "weighted deletion");
      require(inc_test::insertEdges(mutator, group, sample), "weighted optimized restore");
      const auto restored = inc_test::snapshot(*connection, custom, ok);
      require(ok && inc_test::compareSnapshots(initial, restored, "weighted fallback transition"), "stale weighted delta");
      erase_sample(group, sample);
      const auto optimized = inc_test::snapshot(*connection, custom, ok);
      require(ok && inc_test::compareSnapshots(deleted, optimized, "weighted source == delta"), "weighted delta mismatch");
      require(inc_test::cleanupIndex(db, *connection), "weighted cleanup");
      query("ALTER TABLE KNOWS DROP weightProbe");
      query("ALTER TABLE KNOWS ADD weightProbe DOUBLE DEFAULT 0.0");
      query(fill);
      mutator.refresh();
      const auto rebuilt = inc_test::snapshot(*connection, custom, ok);
      require(ok && inc_test::compareSnapshots(optimized, rebuilt, "weighted fresh FILL"), "weighted FILL mismatch");
      require(inc_test::insertEdges(mutator, group, sample), "weighted restore");
    }
    connection.reset();
    db.Close();
    std::cout << "IC_PATH_BOUNDARIES PASS\n";
  } catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
