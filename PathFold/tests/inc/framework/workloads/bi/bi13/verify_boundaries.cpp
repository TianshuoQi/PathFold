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
#include "framework/workloads/bi/validation.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/compiler/planner/gopt_planner.h"

int main(int argc, char** argv) {
  if (argc != 2 || std::filesystem::exists(argv[1])) return 2;
  try {
    auto require = [](bool ok, const char* message) {
      if (!ok) throw std::runtime_error(message);
    };
    setenv("NEUG_BI13_END_DATE", "2012-11-11", 1);
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false), "open");
    auto connection = db.Connect();
    for (const auto* query : {
        "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE POST(id INT64 PRIMARY KEY,creationDate TIMESTAMP)",
        "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY,creationDate TIMESTAMP)",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON,creationDate TIMESTAMP)",
        "CREATE(:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3})",
        "CREATE(:POST{id:1,creationDate:TIMESTAMP('2012-11-10')}),(:POST{id:2,creationDate:TIMESTAMP('2012-11-11')}),(:POST{id:3,creationDate:TIMESTAMP('2012-11-12')})",
        "CREATE(:COMMENT{id:1,creationDate:TIMESTAMP('2012-11-10')}),(:COMMENT{id:2,creationDate:TIMESTAMP('2012-11-11')}),(:COMMENT{id:3,creationDate:TIMESTAMP('2012-11-12')})",
        "MATCH(m:POST),(p:PERSON{id:1}) CREATE(m)-[:HASCREATOR{creationDate:TIMESTAMP('2020-01-01')}]->(p)",
        "MATCH(m:POST{id:1}),(p:PERSON{id:1}) CREATE(m)-[:HASCREATOR{creationDate:TIMESTAMP('2010-01-01')}]->(p)",
        "MATCH(m:COMMENT),(p:PERSON{id:2}) CREATE(m)-[:HASCREATOR{creationDate:TIMESTAMP('2020-01-01')}]->(p)"})
      require(inc_test::execute(*connection, query), query);
    require(inc_test::execute(*connection, "ALTER TABLE PERSON ADD alternate INT64 DEFAULT 0"), "alternate key");
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db.GetPlanner().get());
    require(planner != nullptr, "planner");
    const std::string prefix = "MATCH (p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT) WHERE m.creationDate ";
    require(planner->materializedSourceDependencies(prefix +
        "< TIMESTAMP('2012-11-11') RETURN p.id,count(m)", 1).filteredNodeCount.has_value(), "eligible filter proof");
    require(!planner->materializedSourceDependencies(prefix +
        "<= TIMESTAMP('2012-11-11') RETURN p.id,count(m)", 1).filteredNodeCount, "inclusive filter must fall back");
    require(!planner->materializedSourceDependencies(prefix +
        "< TIMESTAMP('2012-11-11') RETURN p.alternate,count(m)", 1).filteredNodeCount, "non-primary group key must fall back");
    require(!planner->materializedSourceDependencies(prefix +
        "< TIMESTAMP('2012-11-11') RETURN p.id,count(DISTINCT m)", 1).filteredNodeCount, "distinct count must fall back");
    const auto* spec = inc_test::findIndexSpec("bi13");
    require(spec != nullptr, "BI13 definition");
    inc_test::DirectMutator mutator(db);
    neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
    for (auto group : spec->edge_groups) {
      for (auto& variant : group.variants) variant.delete_by_properties = true;
      require(inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "setup");
      mutator.refresh();
      require(inc_test::bi::validateIndependentCounts(db, *spec, "initial"), "initial truth");
      bool ok;
      const auto initial = inc_test::snapshot(*connection, *spec, ok);
      require(ok, "snapshot");
      const auto sample = inc_test::sampleEdges(db, *connection, group, 100, 42, ok);
      require(ok, "sample");
      const auto fingerprint = inc_test::baseEdgeFingerprint(db, group);
      for (int round = 0; round < 2; ++round) {
        require(inc_test::deleteEdges(mutator, group, sample), "delete");
        require(inc_test::bi::validateIndependentCounts(db, *spec, "deleted"), "deleted truth");
        const auto deleted = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "rebuild");
        mutator.refresh();
        const auto rebuilt = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(deleted, rebuilt, "BI13 deleted versus FILL"), "deleted comparison");
        require(inc_test::insertEdges(mutator, group, sample), "insert");
        const auto restored = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::compareSnapshots(initial, restored, "BI13 restored") &&
                    fingerprint == inc_test::baseEdgeFingerprint(db, group), "restoration");
        require(inc_test::bi::validateIndependentCounts(db, *spec, "restored"), "restored truth");
      }
      require(db.getFillIndexRegistry().GetMaintenanceTiming("PERSON(bi13MessageCount)").anchored_degree_batches > 0,
              "filtered count path was not used");
      const auto& variant = group.variants.front();
      const auto src = db.schema().get_vertex_label_id(variant.source_label);
      const auto dst = db.schema().get_vertex_label_id("PERSON");
      const auto rel = db.schema().get_edge_label_id("HASCREATOR");
      std::vector<std::pair<neug::vid_t,int32_t>> oe,ie;
      const auto adjacent = db.graph().GetGenericOutgoingGraphView(src,dst,rel,0).get_edges(0);
      const auto first = adjacent.begin();
      require(first != adjacent.end(), "abort edge");
      oe.emplace_back(0,first.get_offset());ie.emplace_back(first.get_vertex(),-1);
      for (bool fail : {false,true}) {
        neug::EmbeddedTransaction transaction(db.graph(),allocator,nullptr,&db.getFillIndexRegistry());
        bool injected=false;
        if (fail) setenv("NEUG_TEST_FAIL_SOURCE_REFRESH","1",1);
        try { require(transaction.transaction.BatchDeleteEdges(src,dst,rel,oe,ie).ok(), "transaction delete"); }
        catch (const std::exception& e) { injected=std::string(e.what()).find("Injected source refresh failure")!=std::string::npos; if(!injected) throw; }
        unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
        transaction.transaction.Abort();
        require(!fail || injected,"failure injection");
        require(inc_test::bi::validateIndependentCounts(db,*spec,"aborted"),"abort truth");
        require(fingerprint==inc_test::baseEdgeFingerprint(db,group),"abort base");
      }
      // Property changes must invalidate pending deltas and preserve the
      // existing source refresh behavior, including the strict date boundary.
      const auto node = variant.source_label;
      require(inc_test::execute(*connection,"MATCH(m:"+node+"{id:1}) SET m.creationDate=TIMESTAMP('2012-11-11')"),"date at cutoff");
      require(inc_test::bi::validateIndependentCounts(db,*spec,"date-at-cutoff"),"date truth");
      require(inc_test::execute(*connection,"MATCH(m:"+node+"{id:1}) SET m.creationDate=TIMESTAMP('2012-11-10')"),"date restore");
      require(inc_test::deleteEdges(mutator,group,sample) && inc_test::insertEdges(mutator,group,sample),"reuse after date change");
      require(inc_test::bi::validateIndependentCounts(db,*spec,"reused"),"reuse truth");
    }
    connection->Close();connection.reset();db.Close();
    std::cout << "BI13_BOUNDARIES PASS\n";
    return 0;
  } catch(const std::exception& error) {
    unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
    std::cerr << "BI13_BOUNDARIES FAIL " << error.what() << '\n';
    return 1;
  }
}
