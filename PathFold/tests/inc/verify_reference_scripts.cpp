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
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>

#include "bi_test_common.h"
#include "glog/logging.h"

namespace {

bool expectRows(neug::Connection& connection, const std::string& query,
                const std::vector<std::string>& expected) {
  const bi_test::IndexSpec check{"reference-check", {query}, {}};
  bool ok = false;
  const auto actual = bi_test::snapshot(connection, check, ok);
  return ok && bi_test::compareSnapshots(actual, expected, query);
}

bool createFixture(neug::Connection& connection) {
  const std::vector<std::string> schema = {
      "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
      "CREATE NODE TABLE PLACE(id INT64 PRIMARY KEY, name STRING)",
      "CREATE NODE TABLE FORUM(id INT64 PRIMARY KEY)",
      "CREATE NODE TABLE POST(id INT64 PRIMARY KEY, creationDate TIMESTAMP)",
      "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY, creationDate TIMESTAMP)",
      "CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)",
      "CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE, creationDate "
      "TIMESTAMP)",
      "CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON, creationDate "
      "TIMESTAMP)",
      "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST, creationDate "
      "TIMESTAMP)",
      "CREATE REL TABLE HASCREATOR(FROM POST TO PERSON, FROM COMMENT TO "
      "PERSON, "
      "creationDate TIMESTAMP)",
      "CREATE REL TABLE REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT, "
      "creationDate TIMESTAMP)",
      "CREATE REL TABLE LIKES(FROM PERSON TO POST, FROM PERSON TO COMMENT, "
      "creationDate TIMESTAMP)",
      "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON, creationDate TIMESTAMP)"};
  for (const auto& query : schema) {
    if (!bi_test::execute(connection, query))
      return false;
  }
  for (int id = 1; id <= 4; ++id) {
    if (!bi_test::execute(connection,
                          "CREATE (:PERSON {id: " + std::to_string(id) + "})"))
      return false;
  }
  const std::vector<std::string> nodes = {
      "CREATE (:PLACE {id: 1, name: 'Country A'})",
      "CREATE (:PLACE {id: 2, name: 'Country B'})",
      "CREATE (:PLACE {id: 11, name: 'City A'})",
      "CREATE (:PLACE {id: 12, name: 'City B'})",
      "CREATE (:FORUM {id: 1})",
      "CREATE (:FORUM {id: 2})",
      "CREATE (:POST {id: 101, creationDate: TIMESTAMP('2011-12-31 "
      "23:59:59')})",
      "CREATE (:POST {id: 102, creationDate: TIMESTAMP('2012-01-01 "
      "00:00:00')})",
      "CREATE (:POST {id: 103, creationDate: TIMESTAMP('2012-06-01 "
      "00:00:00')})",
      "CREATE (:COMMENT {id: 201, creationDate: TIMESTAMP('2011-12-31 "
      "23:59:59')})",
      "CREATE (:COMMENT {id: 202, creationDate: TIMESTAMP('2011-12-31 "
      "23:59:59')})",
      "CREATE (:COMMENT {id: 203, creationDate: TIMESTAMP('2012-01-01 "
      "00:00:00')})",
      "CREATE (:COMMENT {id: 204, creationDate: TIMESTAMP('2012-06-01 "
      "00:00:00')})"};
  for (const auto& query : nodes) {
    if (!bi_test::execute(connection, query))
      return false;
  }
  auto edge = [&](const std::string& source, int from, const std::string& label,
                  const std::string& destination, int to) {
    const auto properties =
        label == "ISPARTOF"
            ? ""
            : " {creationDate: TIMESTAMP('2011-01-01 00:00:00')}";
    return bi_test::execute(
        connection, "MATCH (a:" + source + " {id: " + std::to_string(from) +
                        "}), (b:" + destination +
                        " {id: " + std::to_string(to) +
                        "}) CREATE (a)-[:" + label + properties + "]->(b)");
  };
  return edge("PLACE", 11, "ISPARTOF", "PLACE", 1) &&
         edge("PLACE", 12, "ISPARTOF", "PLACE", 2) &&
         edge("PERSON", 1, "ISLOCATEDIN", "PLACE", 11) &&
         edge("PERSON", 2, "ISLOCATEDIN", "PLACE", 11) &&
         edge("PERSON", 3, "ISLOCATEDIN", "PLACE", 12) &&
         edge("PERSON", 4, "ISLOCATEDIN", "PLACE", 12) &&
         edge("FORUM", 1, "HASMEMBER", "PERSON", 1) &&
         edge("FORUM", 1, "HASMEMBER", "PERSON", 2) &&
         edge("FORUM", 1, "HASMEMBER", "PERSON", 3) &&
         edge("FORUM", 1, "CONTAINEROF", "POST", 101) &&
         edge("FORUM", 1, "CONTAINEROF", "POST", 102) &&
         edge("FORUM", 2, "CONTAINEROF", "POST", 103) &&
         edge("POST", 101, "HASCREATOR", "PERSON", 1) &&
         edge("POST", 102, "HASCREATOR", "PERSON", 2) &&
         edge("POST", 103, "HASCREATOR", "PERSON", 3) &&
         edge("COMMENT", 201, "HASCREATOR", "PERSON", 2) &&
         edge("COMMENT", 202, "HASCREATOR", "PERSON", 1) &&
         edge("COMMENT", 203, "HASCREATOR", "PERSON", 3) &&
         edge("COMMENT", 204, "HASCREATOR", "PERSON", 2) &&
         edge("COMMENT", 201, "REPLYOF", "POST", 101) &&
         edge("COMMENT", 202, "REPLYOF", "COMMENT", 201) &&
         edge("COMMENT", 203, "REPLYOF", "POST", 102) &&
         edge("COMMENT", 204, "REPLYOF", "COMMENT", 202) &&
         edge("PERSON", 1, "LIKES", "POST", 102) &&
         edge("PERSON", 2, "LIKES", "POST", 101) &&
         edge("PERSON", 3, "LIKES", "POST", 101) &&
         edge("PERSON", 1, "LIKES", "COMMENT", 201) &&
         edge("PERSON", 2, "LIKES", "COMMENT", 202) &&
         edge("PERSON", 3, "LIKES", "COMMENT", 204) &&
         edge("PERSON", 1, "KNOWS", "PERSON", 2) &&
         edge("PERSON", 2, "KNOWS", "PERSON", 3);
}

bool checkReferenceSemantics(neug::NeugDB& db, neug::Connection& connection) {
  const auto& bi13 = *bi_test::findIndexSpec("bi13");
  // Include before/at/after-boundary messages, both labels, and a zero-count
  // person. Rebuilding with another date must replace the old FILL definition.
  ::setenv("BI13_END_DATE", "2012-01-01", 1);
  if (!bi_test::setupIndex(connection, bi13) ||
      !expectRows(connection,
                  "MATCH (p:PERSON) RETURN p.id, p.bi13MessageCount",
                  {"0:1, 2", "0:2, 1", "0:3, 0", "0:4, 0"}) ||
      !bi_test::cleanupIndex(db, connection, &bi13))
    return false;
  ::setenv("BI13_END_DATE", "2013-01-01", 1);
  if (!bi_test::setupIndex(connection, bi13) ||
      !expectRows(connection,
                  "MATCH (p:PERSON) RETURN p.id, p.bi13MessageCount",
                  {"0:1, 2", "0:2, 3", "0:3, 2", "0:4, 0"}) ||
      !bi_test::cleanupIndex(db, connection, &bi13))
    return false;
  const auto& bi4 = *bi_test::findIndexSpec("bi4");
  if (!bi_test::setupIndex(connection, bi4) ||
      !expectRows(connection,
                  "MATCH (f:FORUM) RETURN f.id, f.bi4MaxCountryMemberCount",
                  {"0:1, 2", "0:2, 0"}) ||
      !bi_test::cleanupIndex(db, connection, &bi4))
    return false;
  const auto& bi17 = *bi_test::findIndexSpec("bi17");
  return bi_test::setupIndex(connection, bi17) &&
         expectRows(
             connection,
             "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
             {"0:201, 101", "0:202, 101", "0:203, 102", "0:204, 101"}) &&
         expectRows(connection,
                    "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
                    {"0:101, 101", "0:102, 102", "0:103, 103"}) &&
         bi_test::cleanupIndex(db, connection, &bi17);
}

}  // namespace

int main(int argc, char* argv[]) {
  google::InitGoogleLogging(argv[0]);
  if (argc > 2) {
    std::cerr << "Usage: " << argv[0] << " [NEW_FIXTURE_DB]" << std::endl;
    return 2;
  }
  std::filesystem::path path;
  if (argc == 2) {
    path = argv[1];
  } else {
    auto temporary =
        (std::filesystem::temp_directory_path() / "pathfold-bi-reference-XXXXXX")
            .string();
    if (::mkdtemp(temporary.data()) == nullptr) {
      std::cerr << "Cannot create temporary fixture directory" << std::endl;
      return 2;
    }
    path = std::filesystem::path(temporary) / "db";
  }
  if (std::filesystem::exists(path)) {
    std::cerr << "Fixture database must not already exist: " << path
              << std::endl;
    return 2;
  }
  neug::NeugDB db;
  if (!db.Open(path.string(), 4, neug::DBMode::READ_WRITE, "gopt", false, true,
               false, true))
    return 1;
  auto connection = db.Connect();
  const bool ok =
      createFixture(*connection) && checkReferenceSemantics(db, *connection);
  connection->Close();
  connection.reset();
  db.Close();
  std::cout << "Reference scripts: " << (ok ? "PASS" : "FAIL")
            << "\nFixture database: " << path << std::endl;
  return ok ? 0 : 1;
}
