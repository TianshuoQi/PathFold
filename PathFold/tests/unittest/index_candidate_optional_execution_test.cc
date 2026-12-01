/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 */
#include <gtest/gtest.h>
#include <cstdlib>
#include <filesystem>
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"

namespace {
// Differential checks of the recovery equations on the execution engine.
// Properties below represent already-built local COUNT statistics. No automatic
// index rewrite or FILL registration is involved in the comparison.
class OptionalIndexExecution : public ::testing::Test {
 protected:
  void SetUp() override {
    char path[] = "/tmp/neug-optional-enumeration-XXXXXX";
    auto* created = mkdtemp(path);
    ASSERT_NE(created, nullptr);
    directory = created;
    db = std::make_unique<neug::NeugDB>();
    neug::NeugDBConfig config;
    config.data_dir = directory;
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.enable_auto_compaction = false;
    ASSERT_TRUE(db->Open(config));
    connection = db->Connect();
    for (const auto& text :
         {"CREATE NODE TABLE Person(id INT64, score INT64, PRIMARY KEY(id))",
          "CREATE NODE TABLE Message(id INT64, likes INT64, replies INT64, "
          "PRIMARY KEY(id))",
          "CREATE NODE TABLE Tag(id INT64, name STRING, PRIMARY KEY(id))",
          "CREATE REL TABLE LIKES(FROM Person TO Message)",
          "CREATE REL TABLE REPLYOF(FROM Message TO Message)",
          "CREATE REL TABLE HASCREATOR(FROM Message TO Person)",
          "CREATE REL TABLE HASTAG(FROM Message TO Tag)",
          "CREATE (:Person {id:1,score:0})",
          "CREATE (:Person {id:2,score:0})",
          "CREATE (:Person {id:3,score:0})",
          "CREATE (:Message {id:1,likes:2,replies:3})",
          "CREATE (:Message {id:2,likes:0,replies:0})",
          "CREATE (:Message {id:3,likes:1,replies:0})",
          "CREATE (:Message {id:10,likes:0,replies:0})",
          "CREATE (:Message {id:11,likes:0,replies:0})",
          "CREATE (:Message {id:12,likes:0,replies:0})",
          "CREATE (:Tag {id:1,name:'Music'})",
          "CREATE (:Tag {id:2,name:'Music'})",
          "MATCH (p:Person),(m:Message) WHERE p.id>=2 AND p.id<=3 AND m.id=1 "
          "CREATE "
          "(p)-[:LIKES]->(m)",
          "MATCH (p:Person),(m:Message) WHERE p.id=3 AND m.id=3 CREATE "
          "(p)-[:LIKES]->(m)",
          "MATCH (r:Message),(m:Message) WHERE r.id>=10 AND r.id<=12 AND "
          "m.id=1 "
          "CREATE (r)-[:REPLYOF]->(m)",
          "MATCH (m:Message),(p:Person) WHERE m.id>=1 AND m.id<=2 AND p.id=1 "
          "CREATE "
          "(m)-[:HASCREATOR]->(p)",
          "MATCH (m:Message),(t:Tag) WHERE m.id=1 CREATE (m)-[:HASTAG]->(t)",
          "MATCH (m:Message),(t:Tag) WHERE m.id=2 AND t.id=1 CREATE "
          "(m)-[:HASTAG]->(t)"}) {
      auto result = connection->Query(text);
      ASSERT_TRUE(result) << text << ": " << result.error().ToString();
    }
  }
  void TearDown() override {
    if (connection)
      connection->Close();
    if (db)
      db->Close();
    if (!directory.empty())
      std::filesystem::remove_all(directory);
  }
  std::vector<std::vector<int64_t>> rows(const std::string& text) {
    auto result = connection->Query(text);
    if (!result)
      throw std::runtime_error(result.error().ToString() + "\n" + text);
    const auto& data = result.value().response();
    std::vector<std::vector<int64_t>> out(data.row_count());
    for (size_t row = 0; row < out.size(); ++row)
      for (const auto& column : data.arrays())
        out[row].push_back(column.int64_array().values(row));
    return out;
  }
  std::string directory;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(OptionalIndexExecution, MissingAndAllNullMatchesHaveDifferentCounts) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) "
      "RETURN m.id AS id,COUNT(*) AS rowCount,COUNT(p) AS likes,"
      "COUNT(CASE WHEN p.id>=0 THEN NULL ELSE p.score END) AS scored,"
      "COUNT(CASE WHEN p.score IS NULL THEN 0 ELSE p.score END) AS filled "
      "ORDER BY id");
  auto recovered = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "RETURN m.id AS id,CASE WHEN m.likes=0 THEN 1 ELSE m.likes END AS "
      "rowCount,"
      "m.likes AS likes,0 AS scored,"
      "CASE WHEN m.likes=0 THEN 1 ELSE m.likes END AS filled ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{
                          {1, 2, 2, 0, 2}, {2, 1, 0, 0, 1}, {3, 1, 1, 0, 1}}));
}
TEST_F(OptionalIndexExecution, Bi5KeepsInputMultiplicityAndWithBoundaries) {
  const std::string prefix =
      "MATCH (t:Tag "
      "{name:'Music'})<-[:HASTAG]-(m:Message)-[:HASCREATOR]->(p:Person) ";
  auto original =
      rows(prefix +
           "OPTIONAL MATCH (m)<-[:LIKES]-(l:Person) WITH p,m,COUNT(l) AS likes "
           "OPTIONAL MATCH (m)<-[:REPLYOF]-(r:Message) WITH p,m,likes,COUNT(r) "
           "AS replies "
           "RETURN m.id AS id,likes,replies ORDER BY id");
  auto recovered = rows(prefix +
                        "WITH p,m,SUM(m.likes) AS likes "
                        "WITH p,m,likes,SUM(m.replies) AS replies "
                        "RETURN m.id AS id,likes,replies ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original,
            (std::vector<std::vector<int64_t>>{{1, 4, 3}, {2, 0, 0}}));
}
TEST_F(OptionalIndexExecution, FalseLocalOnConditionPreservesOuterRows) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE p.score<0 "
      "RETURN m.id AS id,COUNT(*) AS rowCount,COUNT(p) AS likes ORDER BY id");
  auto recovered = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "RETURN m.id AS id,1 AS rowCount,0 AS likes ORDER BY id");
  EXPECT_EQ(original, recovered);
}
TEST_F(OptionalIndexExecution, PartialFinalizerRunsAfterMultiplicityRecovery) {
  const std::string prefix =
      "MATCH (t:Tag {name:'Music'})<-[:HASTAG]-(m:Message) ";
  auto original =
      rows(prefix +
           "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) "
           "RETURN m.id AS id, 100 / (1 + COUNT(p)) AS score ORDER BY id");
  auto recovered =
      rows(prefix +
           "RETURN m.id AS id, 100 / (1 + SUM(m.likes)) AS score ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1, 20}, {2, 100}}));
}
TEST_F(OptionalIndexExecution, OuterOnlyOnConditionPreservesUnmatchedRows) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE m.id>1 "
      "RETURN m.id AS id,COUNT(*) AS rowCount,COUNT(p) AS likes ORDER BY id");
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{
      {1,1,0},{2,1,0},{3,1,1}}));
}

TEST_F(OptionalIndexExecution, CorrelatedOnConditionUsesBoundEndpoint) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE p.id>m.id "
      "RETURN m.id AS id,COUNT(p) AS likes ORDER BY id");
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1,2},{2,0},{3,0}}));
}

TEST_F(OptionalIndexExecution, NullableEndpointPropertyKeepsValidOrBranch) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE (CASE WHEN m.id=1 THEN NULL ELSE m.replies END) IS NULL OR p.score>m.replies "
      "RETURN m.id AS id,COUNT(p) AS likes ORDER BY id");
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1,2},{2,0},{3,0}}));
}

TEST_F(OptionalIndexExecution, DistinctEndpointSummaryPreservesGlobalDistinct) {
  // Two tags duplicate each message; the same creator appears in both groups.
  auto original = rows(
      "MATCH (t:Tag)<-[:HASTAG]-(m:Message)-[:HASCREATOR]->(p:Person) "
      "RETURN COUNT(DISTINCT p) AS creators");
  auto recovered = rows(
      "MATCH (t:Tag)<-[:HASTAG]-(m:Message)-[:HASCREATOR]->(p:Person) "
      "WITH DISTINCT t,p RETURN COUNT(DISTINCT p) AS creators");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1}}));
}


TEST_F(OptionalIndexExecution, SameKeyDistinctIgnoresRepeatedOuterInputs) {
  const std::string prefix =
      "MATCH (t:Tag {name:'Music'})<-[:HASTAG]-(m:Message) ";
  auto original = rows(prefix +
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) "
      "RETURN m.id AS id,COUNT(DISTINCT p) AS likes ORDER BY id");
  auto recovered = rows(prefix +
      "RETURN m.id AS id,MAX(m.likes) AS likes ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1,2},{2,0}}));
  auto global = rows("MATCH (m:Message)<-[:LIKES]-(p:Person) RETURN COUNT(DISTINCT p)");
  auto invalid = rows("MATCH (m:Message) WHERE m.id<=3 RETURN SUM(m.likes)");
  EXPECT_NE(global, invalid); // Distinct sets overlap across message keys.
}

TEST_F(OptionalIndexExecution, MinMaxRecoveryIgnoresMultiplicityAndNulls) {
  auto changed = connection->Query("MATCH (p:Person) WHERE p.id=3 SET p.score=5");
  ASSERT_TRUE(changed);
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) RETURN MIN(p.score),MAX(p.score)");
  auto recovered = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) "
      "WITH m,MIN(p.score) AS lo,MAX(p.score) AS hi RETURN MIN(lo),MAX(hi)");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{0,5}}));
}


TEST_F(OptionalIndexExecution, OptionalPrimaryKeyFilterSurvivesJoinFlattening) {
  auto original = rows(
      "MATCH (m:Message) WHERE m.id>=1 AND m.id<=3 "
      "OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE m.id=3 "
      "RETURN m.id AS id,COUNT(p) AS likes ORDER BY id");
  EXPECT_EQ(original, (std::vector<std::vector<int64_t>>{{1,0},{2,0},{3,1}}));
}
}  // namespace
