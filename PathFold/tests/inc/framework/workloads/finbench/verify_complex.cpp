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
#include <fstream>
#include <sstream>
#include <stdexcept>

#include "framework/test_common.h"
#include "framework/workloads/finbench/validation.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/transaction/embedded_transaction.h"

int main(int argc, char** argv) {
  if ((argc != 2 && argc != 3) || std::filesystem::exists(argv[1])) return 2;
  try {
    auto require = [](bool ok, const std::string& message) {
      if (!ok) throw std::runtime_error(message);
    };
    const int64_t size = argc == 3 ? std::stoll(argv[2]) : 8;
    require(size >= 8, "at least eight boundary vertices");
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false), "open");
    auto connection = db.Connect();
    for (const auto* ddl : {
        "CREATE NODE TABLE Person(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Company(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Account(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Loan(id INT64 PRIMARY KEY,loanAmount DOUBLE)",
        "CREATE REL TABLE PersonInvestCompany(FROM Person TO Company,ratio DOUBLE,timestamp TIMESTAMP)",
        "CREATE REL TABLE PersonGuaranteePerson(FROM Person TO Person,timestamp TIMESTAMP,relation STRING)",
        "CREATE REL TABLE PersonApplyLoan(FROM Person TO Loan,timestamp TIMESTAMP,org STRING)",
        "CREATE REL TABLE CompanyOwnAccount(FROM Company TO Account,timestamp TIMESTAMP)",
        "CREATE REL TABLE AccountTransferAccount(FROM Account TO Account,amount DOUBLE,timestamp TIMESTAMP,orderNum INT64,comment STRING,payType STRING,goodsType STRING)"})
      require(inc_test::execute(*connection, ddl), ddl);
    inc_test::DirectMutator mutator(db);
    for (int64_t i = 0; i < size; ++i) {
      neug::vid_t unused;
      for (const auto* label : {"Person", "Company", "Account"})
        require(mutator.interface().AddVertex(db.schema().get_vertex_label_id(label),
            neug::Property::from_int64(std::string(label) == "Company" ? size - 1 - i : i), {}, unused), "vertex");
      require(mutator.interface().AddVertex(db.schema().get_vertex_label_id("Loan"),
          neug::Property::from_int64(i), {neug::Property::from_double((i+1)*16.125)}, unused), "loan");
    }
    const auto* ten = inc_test::findIndexSpec("finbench_tcr10");
    const auto* eleven = inc_test::findIndexSpec("finbench_tcr11");
    const auto* thirteen = inc_test::findIndexSpec("finbench_tcr13");
    std::ifstream input(inc_test::indexDefinitionPath(*eleven));
    std::ostringstream definition; definition << input.rdbuf();
    const auto text = definition.str();
    const auto begin = text.find("FROM (") + 6;
    require(begin >= 6 && text.rfind(");") > begin, "source definition");
    const auto sourceQuery = text.substr(begin, text.rfind(");") - begin);
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db.GetPlanner().get());
    require(planner && planner->materializedSourceDependencies(sourceQuery, 1).partitionedNodeAggregate,
            "source-carrying DISTINCT boundaries must allow independent partitions");
    require(!planner->materializedSourceDependencies(sourceQuery + " LIMIT 1", 1).partitionedNodeAggregate,
            "global limit must not enter source partitions");
    for (const auto* spec : {ten, thirteen}) {
      std::ifstream file(inc_test::indexDefinitionPath(*spec));
      std::ostringstream buffer; buffer << file.rdbuf();
      const auto contents = buffer.str();
      const auto start = contents.rfind("FROM (") + 6;
      const auto query = contents.substr(start, contents.rfind(");") - start);
      require(planner->materializedSourceDependencies(query, 2).partitionedPairAggregate,
              "derived aggregate groups must support source partitions");
      require(!planner->materializedSourceDependencies(query + " LIMIT 1", 2).partitionedPairAggregate,
              "limited derived aggregate must retain the serial source");
    }
    inc_test::EdgeSample investments(1), guarantees(1), loans(1), owners(1), transfers(1);
    for (const auto& row : std::vector<std::vector<std::string>>{
        {"1","1","0.5","2022-01-01"},{"1","1","0.25","2022-01-01"},
        {"2","1","0.5","2022-01-01"},{"1","2","0.5","2022-01-01"},
        {"2","2","0.5","2022-01-01"},{"3","2","0.5","2022-11-29 02:52:22.640"},
        {"3","1","0.5","2021-07-23 06:10:16.747"}}) investments[0].push_back({row});
    for (const auto& pair : std::vector<std::pair<int,int>>{
        {1,1},{1,2},{1,2},{2,1},{2,3},{3,4},{4,5},{5,6},{6,7}})
      guarantees[0].push_back({{std::to_string(pair.first),std::to_string(pair.second),"2022-01-01","family"}});
    guarantees[0].push_back({{"0","7","2022-11-29 02:52:22.640","boundary"}});
    for (const auto& pair : std::vector<std::pair<int,int>>{{1,1},{2,2},{2,2},{3,2},{6,6},{7,7}})
      loans[0].push_back({{std::to_string(pair.first),std::to_string(pair.second),"2020-01-01","bank"}});
    for (const auto& pair : std::vector<std::pair<int,int>>{{1,2},{1,2},{2,2},{3,3}})
      owners[0].push_back({{std::to_string(pair.first),std::to_string(pair.second),"2020-01-01"}});
    for (const auto& row : std::vector<std::vector<std::string>>{
        {"1","2","-5.125","2022-01-01","1","negative","card","food"},
        {"1","2","5.125","2022-01-01","2","cancel","cash","goods"},
        {"2","3","0","2022-01-01","3","zero","card","food"},
        {"2","2","16.5","2022-01-01","4","self","card","food"},
        {"3","4","1","2022-01-01","5","no-owner","card","food"},
        {"1","2","999","2022-11-29 02:52:22.640","6","boundary","card","food"}})
      transfers[0].push_back({row});
    // Thousands of complete source groups exercise independent pipelines,
    // shared DISTINCT neighbors, parallel-edge multiplicity and empty groups.
    for (int64_t i = 8; i < size; ++i) {
      const auto source = std::to_string(i);
      const auto destination = std::to_string(i + 1 == size ? 8 : i + 1);
      investments[0].push_back({{source, source, "0.5", "2022-01-01"}});
      investments[0].push_back({{source, source, "0.25", "2022-01-01"}});
      investments[0].push_back({{destination, source, "0.5", "2022-01-01"}});
      if (i % 7 == 0) investments[0].push_back(investments[0].back());
      guarantees[0].push_back({{source, destination, "2022-01-01", "family"}});
      loans[0].push_back({{source, source, "2020-01-01", "bank"}});
      if (i % 5 == 0) loans[0].push_back({{destination, source, "2020-01-01", "bank"}});
      owners[0].push_back({{source, source, "2020-01-01"}});
      if (i % 3 == 0) owners[0].push_back(owners[0].back());
      transfers[0].push_back({{source, destination, "-5.125", "2022-01-01", source,
                              "negative", "card", "food"}});
      transfers[0].push_back({{source, destination, i % 3 == 0 ? "5.125" : "7.25", "2022-01-01", destination,
                              "cancel", "cash", "goods"}});
    }
    require(inc_test::insertEdges(mutator, ten->edge_groups[0], investments), "investments");
    require(inc_test::insertEdges(mutator, eleven->edge_groups[0], guarantees), "guarantees");
    require(inc_test::insertEdges(mutator, eleven->edge_groups[1], loans), "applications");
    require(inc_test::insertEdges(mutator, thirteen->edge_groups[0], transfers), "transfers");
    require(inc_test::insertEdges(mutator, thirteen->edge_groups[1], owners), "ownership");
    std::vector<std::pair<std::string, int64_t>> ranges;
    const std::string lower = "TIMESTAMP('2021-07-23 06:10:16.747')";
    const std::string upper = "TIMESTAMP('2022-11-29 02:52:22.640')";
    for (bool includeLower : {false, true}) for (bool includeUpper : {false, true}) {
      const auto lo = lower + (includeLower ? " <= e.timestamp" : " < e.timestamp");
      const auto hi = "e.timestamp " + std::string(includeUpper ? "<= " : "< ") + upper;
      ranges.emplace_back(includeLower ? "(" + hi + ") AND (" + lo + ")"
                                      : "(" + lo + ") AND (" + hi + ")",
                          int64_t(includeLower) + int64_t(includeUpper));
    }
    ranges.emplace_back("e.timestamp > " + lower + " OR e.timestamp < " + upper, 2);
    ranges.emplace_back("e.timestamp > " + lower + " AND e.ratio < 0.75", 1);
    ranges.emplace_back("p.id = c.id", 1);
    ranges.emplace_back("p.id <> c.id", 1);
    const inc_test::EdgeSample boundaries{{investments[0][5], investments[0][6]}};
    const auto personLabel = db.schema().get_vertex_label_id("Person");
    neug::vid_t boundaryPerson;
    require(db.graph().get_lid(personLabel, neug::Property::from_int64(3), boundaryPerson, 0), "boundary person");
    for (const auto& [predicate, expected] : ranges) {
      const bool compareKeys = predicate.starts_with("p.id");
      auto checkedPerson = boundaryPerson;
      const inc_test::EdgeSample sample = compareKeys
          ? inc_test::EdgeSample{{investments[0][0], investments[0][1], investments[0][3]}} : boundaries;
      if (compareKeys)
        require(db.graph().get_lid(personLabel, neug::Property::from_int64(1), checkedPerson, 0), "key equality person");
      require(inc_test::execute(*connection, "ALTER TABLE Person ADD rangeCount INT64 DEFAULT 0"), "range column");
      require(inc_test::execute(*connection,
          "FILL Person(rangeCount) FROM (MATCH(p:Person)-[e:PersonInvestCompany]->(c:Company) WHERE " +
          predicate + " RETURN p.id,count(DISTINCT c))"), "range fill");
      mutator.refresh();
      const auto column = db.graph().GetVertexPropertyColumn(personLabel,
          db.schema().get_vertex_schema(personLabel)->get_property_index("rangeCount"));
      require(column->get_prop(checkedPerson).as_int64() == expected, "initial range boundaries");
      require(inc_test::deleteEdges(mutator, ten->edge_groups[0], sample), "range delete");
      require(column->get_prop(checkedPerson).as_int64() == 0, "deleted range boundaries");
      require(inc_test::insertEdges(mutator, ten->edge_groups[0], sample), "range restore");
      require(column->get_prop(checkedPerson).as_int64() == expected, "maintained range boundaries");
      require(inc_test::cleanupIndex(db, *connection, nullptr), "range index cleanup");
      require(inc_test::execute(*connection, "ALTER TABLE Person DROP rangeCount"), "range cleanup");
    }
    for (const auto* spec : {ten, eleven, thirteen}) {
      for (const auto& group : spec->edge_groups) {
        for (const int percent : {50,100}) {
          require(inc_test::cleanupIndex(db,*connection,spec) && inc_test::setupIndex(*connection,*spec),"setup");
          mutator.refresh();
          require(inc_test::validateMaintenanceSubscriptions(db,group),"subscriptions");
          require(inc_test::finbench::validateAggregates(db,*spec,"initial"),"initial oracle");
          bool ok;
          const auto initial=inc_test::snapshot(*connection,*spec,ok);
          require(ok,"snapshot");
          const auto base=inc_test::baseEdgeFingerprint(db,group);
          const auto sample=inc_test::sampleEdges(db,*connection,group,percent,42,ok);
          require(ok,"sample");
          for (int round=0;round<2;++round) {
            require(inc_test::deleteEdges(mutator,group,sample),"delete");
            require(inc_test::finbench::validateAggregates(db,*spec,"deleted"),"delete oracle");
            const auto deleted=inc_test::snapshot(*connection,*spec,ok);
            require(ok && inc_test::cleanupIndex(db,*connection,spec) && inc_test::setupIndex(*connection,*spec),"rebuild");
            mutator.refresh();
            const auto rebuilt=inc_test::snapshot(*connection,*spec,ok);
            require(ok && inc_test::finbench::compareAggregateSnapshots(deleted,rebuilt,"fresh-FILL"),"rebuild snapshot");
            require(inc_test::insertEdges(mutator,group,sample),"restore");
            require(inc_test::finbench::validateAggregates(db,*spec,"restored"),"restore oracle");
            const auto restored=inc_test::snapshot(*connection,*spec,ok);
            require(ok && inc_test::finbench::compareAggregateSnapshots(initial,restored,"restored"),"restore snapshot");
            require(base==inc_test::baseEdgeFingerprint(db,group),"base restore");
          }
        }
        require(inc_test::cleanupIndex(db,*connection,spec) && inc_test::setupIndex(*connection,*spec),"rollback setup");
        mutator.refresh();
        const auto& variant = group.variants.front();
        const auto src = db.schema().get_vertex_label_id(variant.source_label);
        const auto dst = db.schema().get_vertex_label_id(variant.destination_label);
        const auto rel = db.schema().get_edge_label_id(variant.edge_label);
        const auto view = db.graph().GetGenericOutgoingGraphView(src, dst, rel, 0);
        std::vector<std::pair<neug::vid_t, int32_t>> outgoing, incoming;
        db.graph().GetVertexSet(src, 0).foreach_vertex([&](neug::vid_t source) {
          const auto edges = view.get_edges(source);
          for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
            outgoing.emplace_back(source, edge.get_offset());
            incoming.emplace_back(edge.get_vertex(), -1);
          }
        });
        const auto base = inc_test::baseEdgeFingerprint(db, group);
        bool ok;
        const auto before = inc_test::snapshot(*connection, *spec, ok);
        require(ok && !outgoing.empty(), "rollback input");
        neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
        {
          neug::EmbeddedTransaction txn(db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
          setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1);
          setenv("NEUG_TEST_FAIL_SOURCE_REFRESH_TARGET", group.fill_targets.back().c_str(), 1);
          bool failed = false;
          try { txn.transaction.BatchDeleteEdges(src, dst, rel, outgoing, incoming); }
          catch (const std::exception& error) {
            failed = std::string(error.what()).find("Injected source refresh failure") != std::string::npos;
          }
          unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
          unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH_TARGET");
          txn.transaction.Abort();
          require(failed, "missing derived source failure injection");
        }
        require(base == inc_test::baseEdgeFingerprint(db, group), "rollback base fingerprint");
        const auto after = inc_test::snapshot(*connection, *spec, ok);
        require(ok && inc_test::finbench::compareAggregateSnapshots(before, after, "source rollback"),
                "rollback aggregate mismatch");
        require(inc_test::finbench::validateAggregates(db, *spec, "rollback"), "rollback oracle");
      }
      require(inc_test::cleanupIndex(db,*connection,spec),"cleanup");
    }
    connection->Close();connection.reset();db.Close();
    std::cout << "FINBENCH_COMPLEX_BOUNDARIES PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FINBENCH_COMPLEX_BOUNDARIES FAIL " << error.what() << '\n';
    return 1;
  }
}
