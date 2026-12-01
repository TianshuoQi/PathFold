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
#include <string>
#include <vector>

#include "framework/test_common.h"
#include "framework/test_driver.h"
#include "framework/typed_scalar_results.h"

// The normal benchmark performs independent count and restoration checks on
// this fixture. A comma-separated list must use different sample sizes while
// retaining one DB lifetime and restoring each physical table between points.
int main(int argc, char** argv) {
  if (argc < 2 || argc > 3 || std::filesystem::exists(argv[1])) return 2;
  const std::string index = argc == 3 ? argv[2] : "bi6";
  if (index != "bi4" && index != "bi5" && index != "bi6" && index != "bi14a") return 2;
  {
    neug::NeugDB db;
    if (!db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false)) return 1;
    auto connection = db.Connect();
    for (const auto* query : {
        "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE LIKES(FROM PERSON TO POST,FROM PERSON TO COMMENT,creationDate TIMESTAMP)",
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO POST,FROM COMMENT TO COMMENT,creationDate TIMESTAMP)",
        "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON,creationDate TIMESTAMP)",
        "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,creationDate TIMESTAMP)",
        "CREATE(:PERSON{id:1}),(:PERSON{id:2})"})
      if (!inc_test::execute(*connection, query)) return 1;
    // Conditional cleanup must be a quiet no-op on absent columns, and
    // conditional ADD must preserve an existing column's values.
    std::cout << "CONDITIONAL_PROPERTIES_BEGIN" << std::endl;
    for (const auto* query : {
        "ALTER TABLE PERSON DROP IF EXISTS sessionProbe",
        "ALTER TABLE PERSON ADD IF NOT EXISTS sessionProbe INT64 DEFAULT 7",
        "ALTER TABLE PERSON ADD IF NOT EXISTS sessionProbe INT64 DEFAULT 9"})
      if (!inc_test::execute(*connection, query)) return 1;
    auto values = connection->Query("MATCH(p:PERSON) RETURN p.sessionProbe", "read");
    if (!values || values->length() != 2) return 1;
    for (size_t i = 0; i < values->length(); ++i)
      if (neug::test::exact_row_values(*values, i) != std::vector<std::string>{"7"}) return 1;
    for (const auto* query : {
        "ALTER TABLE PERSON DROP IF EXISTS sessionProbe",
        "ALTER TABLE PERSON DROP IF EXISTS sessionProbe"})
      if (!inc_test::execute(*connection, query)) return 1;
    if (db.schema().vertex_has_property("PERSON", "sessionProbe")) return 1;
    std::cout << "CONDITIONAL_PROPERTIES_END" << std::endl;
    if (connection->Query("ALTER TABLE PERSON DROP sessionProbe", "update")) return 1;
    if (!inc_test::execute(*connection, "ALTER TABLE PERSON ADD sessionProbe INT64 DEFAULT 7")) return 1;
    if (connection->Query("ALTER TABLE PERSON ADD sessionProbe INT64 DEFAULT 9", "update")) return 1;
    if (!inc_test::execute(*connection, "ALTER TABLE PERSON DROP sessionProbe")) return 1;
    std::cout << "CONDITIONAL_PROPERTIES_RESULT PASS" << std::endl;
    for (int i = 0; i < 128; ++i)
      if (!inc_test::execute(*connection, "CREATE(:POST{id:" + std::to_string(i) +
          "}),(:COMMENT{id:" + std::to_string(i) + "})")) return 1;
    for (const auto* query : {
        "MATCH(p:PERSON{id:1}),(m:POST) CREATE(p)-[:LIKES{creationDate:TIMESTAMP('2012-01-01')}]->(m)",
        "MATCH(p:PERSON{id:2}),(m:COMMENT) CREATE(p)-[:LIKES{creationDate:TIMESTAMP('2012-01-01')}]->(m)",
        "MATCH(p:PERSON{id:2}),(m:POST) CREATE(m)-[:HASCREATOR{creationDate:TIMESTAMP('2012-01-01')}]->(p)",
        "MATCH(p:PERSON{id:1}),(m:COMMENT) CREATE(m)-[:HASCREATOR{creationDate:TIMESTAMP('2012-01-01')}]->(p)"})
      if (!inc_test::execute(*connection, query)) return 1;
    for (int i = 0; i < 128; ++i) {
      for (const auto& destination : {"POST{id:" + std::to_string(i),
                                     "COMMENT{id:" + std::to_string((i + 1) % 128)}) {
        // BI4 traverses unbounded REPLYOF paths; use an acyclic reply chain.
        if (index == "bi4" && i == 127 && destination.starts_with("COMMENT")) continue;
        if (!inc_test::execute(*connection,
            "MATCH(c:COMMENT{id:" + std::to_string(i) + "}),(p:" + destination +
            "}) CREATE(c)-[:REPLYOF{creationDate:TIMESTAMP('2012-01-01')}]->(p)")) return 1;
      }
    }
    if (!inc_test::execute(*connection,
        "MATCH(a:PERSON{id:1}),(b:PERSON{id:2}) CREATE"
        "(a)-[:KNOWS{creationDate:TIMESTAMP('2012-01-01')}]->(b),"
        "(b)-[:KNOWS{creationDate:TIMESTAMP('2012-01-01')}]->(a)")) return 1;
    std::cout << "CONDITIONAL_EDGE_PROPERTIES_BEGIN" << std::endl;
    for (const auto* query : {
        "ALTER TABLE KNOWS DROP IF EXISTS sessionProbe",
        "ALTER TABLE KNOWS ADD IF NOT EXISTS sessionProbe INT64 DEFAULT 7",
        "ALTER TABLE KNOWS ADD IF NOT EXISTS sessionProbe INT64 DEFAULT 9"})
      if (!inc_test::execute(*connection, query)) return 1;
    auto edge_values = connection->Query("MATCH()-[e:KNOWS]->() RETURN e.sessionProbe", "read");
    if (!edge_values || edge_values->length() != 2) return 1;
    for (size_t i = 0; i < edge_values->length(); ++i)
      if (neug::test::exact_row_values(*edge_values, i) != std::vector<std::string>{"7"}) return 1;
    for (const auto* query : {
        "ALTER TABLE KNOWS DROP IF EXISTS sessionProbe",
        "ALTER TABLE KNOWS DROP IF EXISTS sessionProbe"})
      if (!inc_test::execute(*connection, query)) return 1;
    std::cout << "CONDITIONAL_EDGE_PROPERTIES_END" << std::endl;
    if (connection->Query("ALTER TABLE KNOWS DROP sessionProbe", "update")) return 1;
    if (!inc_test::execute(*connection, "ALTER TABLE KNOWS ADD sessionProbe INT64 DEFAULT 7")) return 1;
    if (connection->Query("ALTER TABLE KNOWS ADD sessionProbe INT64 DEFAULT 9", "update")) return 1;
    if (!inc_test::execute(*connection, "ALTER TABLE KNOWS DROP sessionProbe")) return 1;
    std::cout << "CONDITIONAL_EDGE_PROPERTIES_RESULT PASS" << std::endl;
    if (index == "bi4") {
      for (const auto* query : {
          "CREATE NODE TABLE FORUM(id INT64 PRIMARY KEY)",
          "CREATE NODE TABLE PLACE(id INT64 PRIMARY KEY)",
          "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST,creationDate TIMESTAMP)",
          "CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON)",
          "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE)",
          "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
          "CREATE(:FORUM{id:1}),(:PLACE{id:1}),(:PLACE{id:2})",
          "MATCH(f:FORUM),(p:POST) CREATE(f)-[:CONTAINEROF{creationDate:TIMESTAMP('2012-01-01')}]->(p)",
          "MATCH(f:FORUM),(p:PERSON) CREATE(f)-[:HASMEMBER]->(p)",
          "MATCH(p:PERSON),(c:PLACE{id:1}) CREATE(p)-[:ISLOCATEDIN]->(c)",
          "MATCH(a:PLACE{id:1}),(b:PLACE{id:2}) CREATE(a)-[:ISPARTOF]->(b)"})
        if (!inc_test::execute(*connection, query)) return 1;
    }
    connection.reset();
    db.CreateFinalCheckpoint();
    db.Close();
  }
  unsetenv("NEUG_INC_SKIP_CORRECTNESS");
  std::vector<std::string> arguments{argv[0], argv[1], "1,2,4,8", "4", std::string(argv[1]) + "-logs"};
  std::vector<char*> raw;
  for (auto& argument : arguments) raw.push_back(argument.data());
  const auto code = inc_test::runBenchmark(index, raw.size(), raw.data());
  std::cout << "BENCHMARK_SESSION_RESULT " << (code == 0 ? "PASS" : "FAIL") << std::endl;
  return code;
}
