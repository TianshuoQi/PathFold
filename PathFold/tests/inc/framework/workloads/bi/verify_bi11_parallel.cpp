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
#include <string>
#include <tuple>
#include <utility>
#include <vector>

#include "framework/test_common.h"
#include "neug/transaction/embedded_transaction.h"

namespace {

void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

struct Case {
  const char* name;
  std::vector<std::pair<int64_t, int64_t>> located;
  std::vector<std::pair<int64_t, int64_t>> partof;
  bool deleteLocated;
  int64_t deletedSource;
  int64_t deletedDestination;
};

constexpr const char* kCreateTarget =
    "CREATE REL TABLE BI_PERSON_COUNTRY(FROM PERSON TO PLACE, MANY_ONE)";
constexpr const char* kFill =
    "FILL BI_PERSON_COUNTRY() FROM ("
    "MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE) "
    "RETURN person.id,country.id)";

void rebuild(neug::NeugDB& db, neug::Connection& connection) {
  require(inc_test::cleanupIndex(db, connection), "drop FILL index");
  require(inc_test::execute(connection, "DROP TABLE BI_PERSON_COUNTRY"),
          "drop materialized relation");
  require(inc_test::execute(connection, kCreateTarget), "create target");
  require(inc_test::execute(connection, kFill), "fresh FILL");
}

void mutate(neug::NeugDB& db, neug::Allocator& allocator,
            const Case& test, bool insert) {
  const auto sourceLabel = db.schema().get_vertex_label_id(
      test.deleteLocated ? "PERSON" : "PLACE");
  const auto place = db.schema().get_vertex_label_id("PLACE");
  const auto edgeLabel = db.schema().get_edge_label_id(
      test.deleteLocated ? "ISLOCATEDIN" : "ISPARTOF");
  neug::EmbeddedTransaction embedded(
      db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
  auto& txn = embedded.transaction;
  neug::vid_t source, destination;
  require(db.graph().get_lid(sourceLabel,
                              neug::Property::from_int64(test.deletedSource),
                              source, txn.timestamp()) &&
              db.graph().get_lid(place,
                                  neug::Property::from_int64(
                                      test.deletedDestination),
                                  destination, txn.timestamp()),
          "resolve physical mutation endpoints");
  if (insert) {
    require(txn.BatchAddEdges(sourceLabel, place, edgeLabel,
                              std::vector<std::pair<neug::vid_t, neug::vid_t>>{
                                  {source, destination}})
                .ok(),
            "insert one physical source edge");
  } else {
    require(txn.BatchDeleteEdges(
                   sourceLabel, place, edgeLabel,
                   std::vector<std::tuple<neug::vid_t, neug::vid_t>>{
                       {source, destination}})
                .ok(),
            "delete one physical source edge");
  }
  require(txn.Commit(), "commit source mutation");
}

void runCase(const std::filesystem::path& directory, const Case& test) {
  neug::NeugDB db;
  require(db.Open(directory.string(), 4, neug::DBMode::READ_WRITE,
                  "gopt", false, true, false, false),
          "open small fixture database");
  auto connection = db.Connect();
  for (const char* query : {
           "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
           "CREATE NODE TABLE PLACE(id INT64 PRIMARY KEY)",
           "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
           "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
           "CREATE (:PERSON{id:1}),(:PLACE{id:10}),(:PLACE{id:11}),"
           "(:PLACE{id:20})"}) {
    require(inc_test::execute(*connection, query), query);
  }

  neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
  {
    neug::EmbeddedTransaction embedded(
        db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
    auto& txn = embedded.transaction;
    const auto person = db.schema().get_vertex_label_id("PERSON");
    const auto place = db.schema().get_vertex_label_id("PLACE");
    const auto located = db.schema().get_edge_label_id("ISLOCATEDIN");
    const auto partof = db.schema().get_edge_label_id("ISPARTOF");
    auto add = [&](neug::label_t sourceLabel, neug::label_t edgeLabel,
                   const std::vector<std::pair<int64_t, int64_t>>& rows) {
      using Edge = std::tuple<neug::vid_t, neug::vid_t,
                              std::vector<neug::Property>>;
      std::vector<Edge> edges;
      for (const auto& [sourceId, destinationId] : rows) {
        neug::vid_t source, destination;
        require(db.graph().get_lid(
                    sourceLabel, neug::Property::from_int64(sourceId), source,
                    txn.timestamp()) &&
                    db.graph().get_lid(
                        place, neug::Property::from_int64(destinationId),
                        destination, txn.timestamp()),
                "resolve fixture edge endpoints");
        edges.emplace_back(source, destination,
                           std::vector<neug::Property>{});
      }
      require(txn.BatchAddEdges(sourceLabel, place, edgeLabel, edges).ok(),
              "insert fixture source edges");
    };
    add(person, located, test.located);
    add(place, partof, test.partof);
    require(txn.Commit(), "commit fixture source edges");
  }

  require(inc_test::execute(*connection, kCreateTarget), "create target");
  require(inc_test::execute(*connection, kFill), "initial FILL");
  const inc_test::IndexSpec spec{
      test.name,
      {"MATCH (p:PERSON)-[:BI_PERSON_COUNTRY]->(k:PLACE) "
       "RETURN p.id,k.id"},
      {}};
  auto takeSnapshot = [&] {
    bool ok = false;
    auto rows = inc_test::snapshot(*connection, spec, ok);
    require(ok, "read materialized relation snapshot");
    return rows;
  };
  const auto original = takeSnapshot();
  // The BI11 definition explicitly preserves one target edge per source
  // path, even when the two paths share the same endpoint pair.
  require(original.size() == 2,
          std::string(test.name) + " initial FILL lost a duplicate path");

  mutate(db, allocator, test, false);
  const auto afterDelete = takeSnapshot();
  rebuild(db, *connection);
  const auto freshAfterDelete = takeSnapshot();
  require(afterDelete.size() == 1 &&
              inc_test::compareSnapshots(afterDelete, freshAfterDelete,
                                          std::string(test.name) + " DELETE"),
          std::string(test.name) + " DELETE differs from fresh FILL");

  mutate(db, allocator, test, true);
  const auto afterInsert = takeSnapshot();
  rebuild(db, *connection);
  const auto freshAfterInsert = takeSnapshot();
  require(afterInsert.size() == 2 &&
              inc_test::compareSnapshots(afterInsert, freshAfterInsert,
                                          std::string(test.name) + " INSERT") &&
              inc_test::compareSnapshots(afterInsert, original,
                                          std::string(test.name) + " restore"),
          std::string(test.name) + " INSERT differs from fresh FILL");
  require(inc_test::cleanupIndex(db, *connection), "final index cleanup");
  require(inc_test::execute(*connection, "DROP TABLE BI_PERSON_COUNTRY"),
          "final target cleanup");
}

}  // namespace

int main(int argc, char** argv) {
  if (argc != 2 || std::filesystem::exists(argv[1])) return 2;
  try {
    const std::filesystem::path root(argv[1]);
    std::filesystem::create_directories(root);
    const std::vector<Case> cases{
        {"parallel_located", {{1, 10}, {1, 10}}, {{10, 20}}, true, 1, 10},
        {"parallel_partof", {{1, 10}}, {{10, 20}, {10, 20}}, false, 10, 20},
        {"two_cities", {{1, 10}, {1, 11}}, {{10, 20}, {11, 20}}, false, 10, 20}};
    for (const auto& test : cases) runCase(root / test.name, test);
    std::cout << "BI11_PARALLEL_PATHS PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "BI11_PARALLEL_PATHS FAIL: " << error.what() << '\n';
    return 1;
  }
}
