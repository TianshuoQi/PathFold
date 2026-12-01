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
#include <unistd.h>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <string>
#include <utility>

#include "framework/test_common.h"
#include "glog/logging.h"

namespace {

class StderrCapture {
 public:
  StderrCapture() : file_(std::tmpfile()), saved_(::dup(STDERR_FILENO)) {
    std::fflush(stderr);
    if (file_ != nullptr && saved_ >= 0)
      active_ = ::dup2(::fileno(file_), STDERR_FILENO) >= 0;
  }
  ~StderrCapture() {
    if (active_)
      restore();
    if (saved_ >= 0)
      ::close(saved_);
    if (file_ != nullptr)
      std::fclose(file_);
  }
  std::string finish() {
    if (!active_ || file_ == nullptr)
      return {};
    google::FlushLogFiles(google::INFO);
    std::fflush(stderr);
    restore();
    std::rewind(file_);
    std::string output;
    char buffer[4096];
    while (const auto size = std::fread(buffer, 1, sizeof(buffer), file_))
      output.append(buffer, size);
    return output;
  }

 private:
  void restore() {
    ::dup2(saved_, STDERR_FILENO);
    active_ = false;
  }
  FILE* file_ = nullptr;
  int saved_ = -1;
  bool active_ = false;
};

auto advance(neug::QueryResult& result, size_t count) {
  auto it = result.begin();
  for (size_t i = 0; i < count; ++i)
    ++it;
  return it;
}

std::string trim(std::string value) {
  const auto first = value.find_first_not_of(" \t");
  if (first == std::string::npos)
    return {};
  const auto last = value.find_last_not_of(" \t");
  return value.substr(first, last - first + 1);
}

std::pair<std::string, std::string> findFillIndex(
    neug::Connection& connection) {
  auto result = connection.Query("CALL show_indexes() RETURN *;", "read");
  if (!result)
    return {};
  for (size_t row = 0; row < result->length(); ++row) {
    const auto text = (*advance(*result, row)).ToString();
    const auto firstComma = text.find(',');
    const auto secondComma = firstComma == std::string::npos
                                 ? std::string::npos
                                 : text.find(',', firstComma + 1);
    if (firstComma == std::string::npos)
      continue;
    auto table = trim(text.substr(0, firstComma));
    auto name =
        trim(text.substr(firstComma + 1, secondComma == std::string::npos
                                             ? secondComma
                                             : secondComma - firstComma - 1));
    if (name.find("fill_") != std::string::npos)
      return {std::move(table), std::move(name)};
  }
  return {};
}

bool dropFillIndex(neug::Connection& connection,
                   const std::pair<std::string, std::string>& index) {
  const auto& [table, name] = index;
  return !table.empty() && !name.empty() &&
         inc_test::execute(connection, "CALL drop_index('" + table + "', '" +
                                          name + "') RETURN *;");
}

bool setupWhere(neug::Connection& connection) {
  return inc_test::execute(
             connection,
             "ALTER TABLE PERSON ADD IF NOT EXISTS fillWhereFlag BOOL DEFAULT "
             "false") &&
         inc_test::execute(
             connection,
             "ALTER TABLE COMMENT ADD IF NOT EXISTS whereLikeCount INT64 "
             "DEFAULT 0") &&
         inc_test::execute(connection,
                          "FILL COMMENT(whereLikeCount) FROM ("
                          "MATCH (m:COMMENT)<-[:LIKES]-(p:PERSON) "
                          "WHERE p.fillWhereFlag = true "
                          "RETURN m.id, count(p))");
}

bool setupSurvivingWhere(neug::Connection& connection) {
  return inc_test::execute(
             connection,
             "ALTER TABLE COMMENT ADD IF NOT EXISTS whereLikeCountSurvivor "
             "INT64 DEFAULT 0") &&
         inc_test::execute(connection,
                          "FILL COMMENT(whereLikeCountSurvivor) FROM ("
                          "MATCH (m:COMMENT)<-[:LIKES]-(p:PERSON) "
                          "WHERE p.fillWhereFlag = true "
                          "RETURN m.id, count(p))");
}

bool survivingIndexUpdated(neug::Connection& connection, int64_t person) {
  auto result = connection.Query(
      "MATCH (p:PERSON {id: " + std::to_string(person) +
          "})-[:LIKES]->(m:COMMENT) RETURN m.whereLikeCountSurvivor LIMIT 1",
      "read");
  return result && result->length() > 0 &&
         std::stoll((*advance(*result, 0)).ToString()) > 0;
}

int64_t samplePerson(neug::Connection& connection) {
  auto result = connection.Query(
      "MATCH (p:PERSON)-[:LIKES]->(m:COMMENT) RETURN p.id LIMIT 1", "read");
  if (!result || result->length() == 0)
    return -1;
  std::string row = (*advance(*result, 0)).ToString();
  const auto comma = row.find(',');
  return std::stoll(row.substr(0, comma));
}

}  // namespace

int main(int argc, char** argv) {
  google::InitGoogleLogging(argv[0]);
  FLAGS_logtostderr = true;
  const std::filesystem::path database =
      // Default $PATHFOLD_DATA_DIR/bi_sf1; the driver writes to it, so pass a copy.
      argc > 1 ? std::filesystem::path(argv[1])
      : std::getenv("PATHFOLD_DATA_DIR") != nullptr
          ? std::filesystem::path(std::getenv("PATHFOLD_DATA_DIR")) / "bi_sf1"
          : std::filesystem::path();
  neug::NeugDB db;
  db.Open(database.string(), 4, neug::DBMode::READ_WRITE, "gopt", false, true,
          false, false);
  auto connection = db.Connect();
  inc_test::cleanupIndex(db, *connection);

  const int64_t person = samplePerson(*connection);
  if (person < 0 || !setupWhere(*connection))
    return 1;
  const inc_test::IndexSpec spec{
      "where", {"MATCH (m:COMMENT) RETURN m.id, m.whereLikeCount"}, {}};

  if (!inc_test::execute(*connection,
                        "MATCH (p:PERSON {id: " + std::to_string(person) +
                            "}) SET p.fillWhereFlag = true"))
    return 1;
  bool ok = false;
  const auto entered = inc_test::snapshot(*connection, spec, ok);
  if (!ok || !inc_test::cleanupIndex(db, *connection) ||
      !setupWhere(*connection))
    return 1;
  const auto enteredFresh = inc_test::snapshot(*connection, spec, ok);
  bool pass =
      ok && inc_test::compareSnapshots(entered, enteredFresh,
                                      "WHERE false->true == fresh FILL");

  const inc_test::IndexSpec predicateQuery{
      "where-rewrite-query",
      {"MATCH (m:COMMENT)<-[:LIKES]-(p:PERSON) "
       "WHERE p.fillWhereFlag = true AND m.id >= 0 "
       "RETURN m.id, count(p)"},
      {}};
  const inc_test::IndexSpec predicateMaterialized{
      "where-rewrite-materialized",
      {"MATCH (m:COMMENT) WHERE m.id >= 0 AND m.whereLikeCount <> 0 "
       "RETURN m.id, m.whereLikeCount"},
      {}};
  StderrCapture capture;
  const auto rewrittenWhere =
      inc_test::snapshot(*connection, predicateQuery, ok);
  const auto rewriteLog = capture.finish();
  const auto materializedWhere =
      inc_test::snapshot(*connection, predicateMaterialized, ok);
  const bool predicateRewriteApplied =
      rewriteLog.find("Successfully applied index rewrite with index:") !=
      std::string::npos;
  std::cout << "  WHERE predicate rewrite fired and kept residual: "
            << (predicateRewriteApplied ? "OK" : "FAIL") << std::endl;
  pass = ok && predicateRewriteApplied &&
         inc_test::compareSnapshots(rewrittenWhere, materializedWhere,
                                   "covered WHERE removed; residual kept") &&
         pass;

  if (!inc_test::execute(*connection,
                        "MATCH (p:PERSON {id: " + std::to_string(person) +
                            "}) SET p.fillWhereFlag = false"))
    return 1;
  const auto exited = inc_test::snapshot(*connection, spec, ok);
  if (!ok || !inc_test::cleanupIndex(db, *connection) ||
      !setupWhere(*connection))
    return 1;
  const auto exitedFresh = inc_test::snapshot(*connection, spec, ok);
  pass = ok &&
         inc_test::compareSnapshots(exited, exitedFresh,
                                   "WHERE true->false == fresh FILL") &&
         pass;

  const auto droppedIndex = findFillIndex(*connection);
  if (droppedIndex.first.empty() || !setupSurvivingWhere(*connection) ||
      !dropFillIndex(*connection, droppedIndex) ||
      !inc_test::execute(*connection,
                        "MATCH (p:PERSON {id: " + std::to_string(person) +
                            "}) SET p.fillWhereFlag = true"))
    return 1;
  const auto afterDrop = inc_test::snapshot(*connection, spec, ok);
  pass = ok &&
         inc_test::compareSnapshots(afterDrop, exitedFresh,
                                   "DROP_INDEX unregisters WHERE maintainer") &&
         pass;
  const bool survivorUpdated = survivingIndexUpdated(*connection, person);
  std::cout << "  DROP_INDEX preserves other maintainer: "
            << (survivorUpdated ? "OK" : "FAIL") << std::endl;
  pass = survivorUpdated && pass;
  if (!inc_test::execute(*connection,
                        "MATCH (p:PERSON {id: " + std::to_string(person) +
                            "}) SET p.fillWhereFlag = false"))
    return 1;

  inc_test::cleanupIndex(db, *connection);
  inc_test::execute(*connection,
                   "ALTER TABLE COMMENT DROP IF EXISTS whereLikeCount");
  inc_test::execute(*connection,
                   "ALTER TABLE COMMENT DROP IF EXISTS whereLikeCountSurvivor");
  inc_test::execute(*connection,
                   "ALTER TABLE PERSON DROP IF EXISTS fillWhereFlag");
  return pass ? 0 : 1;
}
