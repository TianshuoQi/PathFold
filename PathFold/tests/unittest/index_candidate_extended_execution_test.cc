/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 * http://www.apache.org/licenses/LICENSE-2.0
 */
#include <gtest/gtest.h>
#include <cstdlib>
#include <filesystem>
#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/index/computation_prefix_enumerator.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"

namespace {
// Execution checks for candidate algebra and automatically generated prefix
// sources/residuals. These fixtures never read index.cypher. Explicit scalar
// properties and ROOT edges represent materialized statistics in the algebra
// checks; generated computations are executed and replayed independently below.
class ExtendedIndexExecution : public ::testing::Test {
 protected:
  using Rows = std::vector<std::vector<int64_t>>;
  void SetUp() override {
    char path[] = "/tmp/neug-extended-enumeration-XXXXXX";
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
    for (const auto& query : {
             "CREATE NODE TABLE Person(id INT64, localDistinct INT64, "
             "minValue INT64, maxValue INT64, likeCount INT64, score INT64, "
             "friendsScore INT64, PRIMARY KEY(id))",
             "CREATE NODE TABLE Message(id INT64, value INT64, "
             "creationDate TIMESTAMP, PRIMARY KEY(id))",
             "CREATE NODE TABLE Post(id INT64, PRIMARY KEY(id))",
             "CREATE NODE TABLE Tag(id INT64, name STRING, PRIMARY KEY(id))",
             "CREATE REL TABLE CREATOR(FROM Message TO Person)",
             "CREATE REL TABLE LIKES(FROM Person TO Message)",
             "CREATE REL TABLE HASTAG(FROM Message TO Tag)",
             "CREATE REL TABLE INTEREST(FROM Person TO Tag)",
             "CREATE REL TABLE ANCHOR(FROM Tag TO Person)",
             "CREATE REL TABLE KNOWS(FROM Person TO Person)",
             "CREATE REL TABLE REPLYOF(FROM Message TO Message, "
             "FROM Message TO Post)",
             "CREATE REL TABLE ROOT(FROM Message TO Post, FROM Post TO Post)"})
      run(query);
  }
  void TearDown() override {
    if (connection)
      connection->Close();
    if (db)
      db->Close();
    if (!directory.empty())
      std::filesystem::remove_all(directory);
  }
  void run(const std::string& query) {
    auto result = connection->Query(query);
    if (!result)
      throw std::runtime_error(result.error().ToString() + "\n" + query);
  }
  Rows rows(const std::string& query,
            const neug::execution::ParamsMap& params = {}) {
    auto result = connection->Query(query, "read", params);
    if (!result)
      throw std::runtime_error(result.error().ToString() + "\n" + query);
    const auto& response = result.value().response();
    Rows values(response.row_count());
    for (size_t row = 0; row < values.size(); ++row)
      for (const auto& column : response.arrays())
        values[row].push_back(column.int64_array().values(row));
    return values;
  }
  void link(const std::string& from, int64_t source,
            const std::string& relationship, const std::string& to,
            int64_t destination) {
    run("MATCH (a:" + from + "),(b:" + to + ") WHERE a.id=" +
        std::to_string(source) + " AND b.id=" + std::to_string(destination) +
        " CREATE (a)-[:" + relationship + "]->(b)");
  }
  void countData() {
    run("CREATE (:Person {id:1,localDistinct:2,minValue:7,maxValue:9})");
    run("CREATE (:Person {id:2,localDistinct:2,minValue:9,maxValue:10})");
    run("CREATE (:Person {id:3,localDistinct:0})");
    run("CREATE (:Person {id:4,localDistinct:0})");
    run("CREATE (:Message {id:10,value:7})");
    run("CREATE (:Message {id:11,value:7})");
    run("CREATE (:Message {id:12,value:9})");
    run("CREATE (:Message {id:20,value:9})");
    run("CREATE (:Message {id:21,value:10})");
    run("CREATE (:Message {id:30})");
    for (auto id : {10, 11, 12})
      link("Message", id, "CREATOR", "Person", 1);
    for (auto id : {20, 21})
      link("Message", id, "CREATOR", "Person", 2);
    link("Message", 30, "CREATOR", "Person", 3);
    run("CREATE (:Tag {id:1,name:'same'})");
    run("CREATE (:Tag {id:2,name:'same'})");
    for (auto id : {1, 2, 3, 4}) {
      link("Tag", 1, "ANCHOR", "Person", id);
      link("Tag", 2, "ANCHOR", "Person", id);
    }
  }
  void replayGeneratedPrefixes(const std::string& query,
                               const neug::execution::ParamsMap& params = {}) {
    neug::main::MetadataManager metadata;
    auto schema = neug::Schema::DumpToYaml(db->schema());
    ASSERT_TRUE(schema);
    metadata.updateSchema(schema.value());
    neug::main::ClientContext context(&metadata);
    auto parsed = neug::parser::Parser::parseQuery(query);
    neug::binder::Binder binder(&context);
    auto bound = binder.bindForIndexEnumeration(*parsed.at(0));
    neug::index::Carrier vertex;
    vertex.sourceLabels = {"Person", "Message", "Post", "Tag"};
    vertex.uniqueKey = vertex.coversAllKeys = vertex.preservesNull =
        vertex.preservesGroupPresence = true;
    auto pair = vertex;
    pair.kind = neug::index::CarrierKind::DerivedEdge;
    pair.destinationLabels = vertex.sourceLabels;
    pair.relationshipType = "ProposedSummary";
    neug::index::Limits limits;
    limits.prefixes = true;
    auto result = neug::index::enumerateComputationPrefixes(
        query, *bound, {vertex, pair}, limits);
    ASSERT_FALSE(result.truncated);
    ASSERT_FALSE(result.candidates.empty()) << query;
    const auto expected = rows(query, params);
    ASSERT_FALSE(expected.empty()) << query;
    size_t replayed = 0;
    for (const auto& candidate : result.candidates) {
      SCOPED_TRACE(candidate.toCypher());
      // Execute the automatically generated computation independently, not just
      // its source-plus-residual concatenation or a hand-written formula.
      auto materialized = connection->Query(candidate.toCypher(), "read");
      ASSERT_TRUE(materialized)
          << (materialized ? "" : materialized.error().ToString());
      ASSERT_GT(materialized.value().length(), 0u) << candidate.toCypher();
      for (const auto& use : result.uses) {
        if (use.definitions.at(0) != candidate.definitionKey)
          continue;
        auto computation = candidate.toCypher();
        const auto finalReturn = computation.rfind("\nRETURN ");
        ASSERT_NE(finalReturn, std::string::npos);
        computation.replace(finalReturn + 1, 6, "WITH");
        const auto rewritten = computation + "\n" + use.residualQuery;
        EXPECT_EQ(rows(rewritten, params), expected) << rewritten;
        ++replayed;
      }
    }
    EXPECT_GT(replayed, 0u);
  }
  std::string directory;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(ExtendedIndexExecution, DistinctCountsUseMaxOnlyWhenGroupFixesTheKey) {
  countData();
  const std::string input = "MATCH (:Tag)-[:ANCHOR]->(p:Person) ";
  auto original = rows(input +
                       "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
                       "RETURN p.id AS id,COUNT(DISTINCT CASE WHEN m.id=30 "
                       "THEN NULL ELSE m.value END) AS n "
                       "ORDER BY id");
  auto recovered = rows(input +
                        "RETURN p.id AS id,MAX(p.localDistinct) AS n "
                        "ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (Rows{{1, 2}, {2, 2}, {3, 0}, {4, 0}}));
  EXPECT_NE(original, rows(input +
                           "RETURN p.id AS id,SUM(p.localDistinct) AS n "
                           "ORDER BY id"));

  // Two key groups overlap at value=9. Neither addition nor MAX can recover
  // the cardinality of their union when the final grouping forgets the key.
  auto unionCount = rows("MATCH (p:Person)<-[:CREATOR]-(m:Message) "
                         "WHERE p.id<=2 RETURN COUNT(DISTINCT m.value)");
  EXPECT_EQ(unionCount, (Rows{{3}}));
  EXPECT_EQ(rows("MATCH (p:Person) WHERE p.id<=2 "
                 "RETURN SUM(p.localDistinct),MAX(p.localDistinct)"),
            (Rows{{4, 2}}));
}

TEST_F(ExtendedIndexExecution, MinMaxIgnoreDuplicatesAndKeepNullOnlyGroups) {
  countData();
  const std::string input = "MATCH (:Tag)-[:ANCHOR]->(p:Person) ";
  auto original = rows(input +
                       "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
                       "WITH p,MIN(CASE WHEN m.id=30 THEN NULL ELSE m.value "
                       "END) AS lo,MAX(CASE WHEN m.id=30 THEN NULL ELSE "
                       "m.value END) AS hi RETURN p.id AS id,"
                       "CASE WHEN lo IS NULL THEN -99 ELSE lo END AS low,"
                       "CASE WHEN hi IS NULL THEN -99 ELSE hi END AS high "
                       "ORDER BY id");
  auto recovered = rows(input +
                        "WITH p,MIN(CASE WHEN p.id>=3 THEN NULL ELSE "
                        "p.minValue END) AS lo,MAX(CASE WHEN p.id>=3 THEN NULL "
                        "ELSE p.maxValue END) AS hi RETURN p.id AS id,"
                        "CASE WHEN lo IS NULL THEN -99 ELSE lo END AS low,"
                        "CASE WHEN hi IS NULL THEN -99 ELSE hi END AS high "
                        "ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (Rows{{1, 7, 9}, {2, 9, 10}, {3, -99, -99},
                            {4, -99, -99}}));
  EXPECT_EQ(rows(input + "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
                         "RETURN MIN(CASE WHEN m.id=30 THEN NULL ELSE m.value "
                         "END),MAX(CASE WHEN m.id=30 THEN NULL ELSE m.value "
                         "END)"),
            rows(input + "RETURN MIN(CASE WHEN p.id>=3 THEN NULL ELSE "
                         "p.minValue END),MAX(CASE WHEN p.id>=3 THEN NULL "
                         "ELSE p.maxValue END)"));
}

TEST_F(ExtendedIndexExecution, FilteredIndicatorCandidatePreservesZerosAndInputBags) {
  countData();
  const std::string input = "MATCH (:Tag)-[:ANCHOR]->(p:Person) ";
  const std::string original = input +
      "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
      "RETURN p.id AS id,SUM(CASE WHEN m IS NOT NULL AND "
      "(CASE WHEN m.id=30 THEN NULL ELSE m.value END)<9 "
      "THEN 1 ELSE 0 END) AS n ORDER BY id";
  const auto expected = rows(original);
  EXPECT_EQ(expected, (Rows{{1, 4}, {2, 0}, {3, 0}, {4, 0}}));
  neug::main::MetadataManager metadata;
  const auto schema = neug::Schema::DumpToYaml(db->schema());
  ASSERT_TRUE(schema);
  metadata.updateSchema(schema.value());
  neug::main::ClientContext context(&metadata);
  neug::index::Carrier carrier;
  carrier.sourceLabels = {"Person"};
  carrier.uniqueKey = carrier.coversAllKeys = true;
  carrier.preservesNull = carrier.preservesGroupPresence = true;
  const auto enumeration = context.enumerateIndexCandidates({original}, {}, {carrier});
  ASSERT_EQ(enumeration.candidates.size(), 1u);
  const auto& candidate = enumeration.candidates[0];
  ASSERT_EQ(candidate.columns.size(), 1u);
  EXPECT_EQ(candidate.columns[0].kind, neug::index::ColumnKind::CountRows);
  auto source = candidate.toCypher();
  const auto finalReturn = source.rfind("\nRETURN ");
  ASSERT_NE(finalReturn, std::string::npos);
  source.replace(finalReturn + 1, 6, "WITH");
  source += "\nRETURN key_0.id,value_0";
  run("MATCH(p:Person) SET p.score=0");
  run("FILL Person(score) FROM (" + source + ")");
  EXPECT_EQ(rows(input + "RETURN p.id AS id,SUM(p.score) AS n ORDER BY id"), expected);
}

TEST_F(ExtendedIndexExecution, Bi6NeedsDistinctPrefixBeforeSummingLocalCounts) {
  for (auto id : {1, 2, 3, 4})
    run("CREATE (:Person {id:" + std::to_string(id) +
        ",likeCount:" + (id == 2 ? "3" : "0") + "})");
  run("CREATE (:Tag {id:1,name:'topic'})");
  for (auto id : {10, 11, 12, 20, 21})
    run("CREATE (:Message {id:" + std::to_string(id) + "})");
  for (auto id : {10, 11}) {
    link("Message", id, "CREATOR", "Person", 1);
    link("Message", id, "HASTAG", "Tag", 1);
    link("Person", 2, "LIKES", "Message", id);
  }
  link("Message", 12, "CREATOR", "Person", 4);
  link("Message", 12, "HASTAG", "Tag", 1);
  for (auto id : {20, 21})
    link("Message", id, "CREATOR", "Person", 2);
  link("Person", 3, "LIKES", "Message", 20);
  link("Person", 4, "LIKES", "Message", 20);
  link("Person", 3, "LIKES", "Message", 21);
  const std::string prefix =
      "MATCH (:Tag {id:1})<-[:HASTAG]-(m1:Message)-[:CREATOR]->(p1:Person) "
      "OPTIONAL MATCH (m1)<-[:LIKES]-(p2:Person) ";
  auto original = rows(
      prefix + "OPTIONAL MATCH (p2)<-[:CREATOR]-(m2:Message)"
               "<-[l:LIKES]-(p3:Person) "
               "RETURN p1.id AS id,COUNT(DISTINCT l) AS n ORDER BY id");
  auto normalized = rows(
      prefix + "WITH DISTINCT p1,p2 "
               "OPTIONAL MATCH (p2)<-[:CREATOR]-(m2:Message)"
               "<-[l:LIKES]-(p3:Person) "
               "RETURN p1.id AS id,COUNT(p3) AS n ORDER BY id");
  auto recovered = rows(
      prefix + "WITH DISTINCT p1,p2 RETURN p1.id AS id,"
               "SUM(CASE WHEN p2 IS NULL THEN 0 ELSE p2.likeCount END) AS n "
               "ORDER BY id");
  EXPECT_EQ(original, normalized);
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (Rows{{1, 3}, {4, 0}}));
  EXPECT_NE(original,
            rows(prefix + "RETURN p1.id AS id,"
                          "SUM(CASE WHEN p2 IS NULL THEN 0 ELSE p2.likeCount "
                          "END) AS n ORDER BY id"));
}

TEST_F(ExtendedIndexExecution, GeneralizedCountIsBuiltOnceAndReusedForOver100Selectors) {
  for (auto id : {1, 2, 3, 4})
    run("CREATE (:Person {id:" + std::to_string(id) + "})");
  for (auto id : {10, 11, 12, 20, 21})
    run("CREATE (:Message {id:" + std::to_string(id) + "})");
  for (auto id : {10, 11}) {
    link("Message", id, "CREATOR", "Person", 1);
    link("Person", 2, "LIKES", "Message", id);
  }
  link("Message", 12, "CREATOR", "Person", 4);
  for (auto id : {20, 21})
    link("Message", id, "CREATOR", "Person", 2);
  link("Person", 3, "LIKES", "Message", 20);
  link("Person", 4, "LIKES", "Message", 20);
  link("Person", 3, "LIKES", "Message", 21);
  for (int64_t id = 1; id <= 120; ++id) {
    run("CREATE (:Tag {id:" + std::to_string(id) + ",name:'same'})");
    link("Message", id % 2 ? 10 : 12, "HASTAG", "Tag", id);
  }
  // A second route to the same like witness must not double DISTINCT counts.
  link("Message", 11, "HASTAG", "Tag", 1);
  const std::string query =
      "MATCH (tag:Tag {id:$id})<-[:HASTAG]-(m1:Message)-[:CREATOR]->(p1:Person) "
      "OPTIONAL MATCH (m1)<-[:LIKES]-(p2:Person) "
      "OPTIONAL MATCH (p2)<-[:CREATOR]-(m2:Message)<-[like:LIKES]-(p3:Person) "
      "RETURN p1.id AS id,COUNT(DISTINCT like) AS n ORDER BY id";
  neug::main::MetadataManager metadata;
  auto schema = neug::Schema::DumpToYaml(db->schema());
  ASSERT_TRUE(schema);
  metadata.updateSchema(schema.value());
  neug::main::ClientContext context(&metadata);
  auto parsed = neug::parser::Parser::parseQuery(query);
  neug::binder::Binder binder(&context);
  auto bound = binder.bindForIndexEnumeration(*parsed.at(0));
  neug::index::Carrier pair;
  pair.kind = neug::index::CarrierKind::DerivedEdge;
  pair.sourceLabels = pair.destinationLabels = {"Person", "Tag"};
  pair.relationshipType = "MaterializedCount";
  pair.uniqueKey = pair.coversAllKeys = pair.preservesNull = pair.preservesGroupPresence = true;
  neug::index::Limits limits;
  limits.prefixes = true;
  const auto result = neug::index::enumerateComputationPrefixes(query, *bound, {pair}, limits);
  ASSERT_EQ(result.candidates.size(), 1u);
  ASSERT_EQ(result.uses.size(), 1u);
  const auto& candidate = result.candidates[0];
  ASSERT_EQ(candidate.keys.size(), 2u);
  ASSERT_EQ(candidate.columns.size(), 1u);
  ASSERT_EQ(candidate.toCypher().find("$id"), std::string::npos);
  run("CREATE REL TABLE MaterializedCount(FROM " + candidate.nodes[0].labels[0] +
      " TO " + candidate.nodes[1].labels[0] + ", value_0 INT64)");
  auto computation = candidate.toCypher();
  const auto finalReturn = computation.rfind("\nRETURN ");
  ASSERT_NE(finalReturn, std::string::npos);
  computation.replace(finalReturn + 1, 6, "WITH");
  const auto materialized = rows(computation + "\nRETURN key_0.id,key_1.id,value_0");
  ASSERT_EQ(materialized.size(), 120u);
  for (const auto& row : materialized)
    run("MATCH (a:" + candidate.nodes[0].labels[0] + "),(b:" + candidate.nodes[1].labels[0] +
        ") WHERE a.id=" + std::to_string(row[0]) + " AND b.id=" + std::to_string(row[1]) +
        " CREATE (a)-[:MaterializedCount {value_0:" + std::to_string(row[2]) + "}]->(b)");
  EXPECT_EQ(rows("MATCH ()-[r:MaterializedCount]->() RETURN count(r)"), (Rows{{120}}));
  const auto rewritten = "MATCH (key_0:" + candidate.nodes[0].labels[0] +
      ")-[stored:MaterializedCount]->(key_1:" + candidate.nodes[1].labels[0] +
      ") WITH key_0,key_1,stored.value_0 AS value_0\n" + result.uses[0].residualQuery;
  for (int64_t id = 0; id <= 122; ++id) {
    neug::execution::ParamsMap params;
    params.emplace("id", neug::execution::Value::CreateValue(id));
    const auto expected = rows(query, params);
    EXPECT_EQ(rows(rewritten, params), expected) << "selector=" << id << "\n" << rewritten;
    if (id == 1) {
      EXPECT_EQ(expected, (Rows{{1, 3}}));
    }
    if (id == 2) {
      EXPECT_EQ(expected, (Rows{{4, 0}}));
    }
    if (id == 0 || id > 120) {
      EXPECT_TRUE(expected.empty());
    }
  }
}

TEST_F(ExtendedIndexExecution, GeneralizedRangeFiltersBeforeOriginalTopK) {
  countData();
  const std::string query =
      "MATCH (p:Person) WHERE p.id >= $minimum AND $maximum >= p.id "
      "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
      "WITH p,count(m) AS n ORDER BY n DESC,p.id LIMIT 2 RETURN p.id,n";
  for (int64_t minimum = 0; minimum <= 4; ++minimum) {
    neug::execution::ParamsMap params;
    params.emplace("minimum", neug::execution::Value::CreateValue(minimum));
    params.emplace("maximum", neug::execution::Value::CreateValue(int64_t{4}));
    replayGeneratedPrefixes(query, params);
  }
}

TEST_F(ExtendedIndexExecution, MaxCountPruningReplaysRepeatedKeyTopKGroups) {
  countData();
  for (auto message : {10, 11, 12})
    link("Message", message, "HASTAG", "Tag", 1);
  for (auto message : {10, 11})
    link("Message", message, "HASTAG", "Tag", 2);
  link("Message", 20, "HASTAG", "Tag", 1);
  const std::string query =
      "MATCH (t:Tag)<-[:HASTAG]-(m:Message)-[:CREATOR]->(p:Person) "
      "WHERE p.id >= $minimum WITH t,p,COUNT(m) AS n "
      "ORDER BY n DESC,p.id,t.id LIMIT 2 WITH DISTINCT p RETURN p.id AS id ORDER BY id";
  neug::execution::ParamsMap params;
  params.emplace("minimum", neug::execution::Value::CreateValue(int64_t{1}));
  // Both highest groups belong to the same person. MAX followed directly by
  // LIMIT would incorrectly add person 2; replaying the original ranking must
  // keep only person 1 even though the pruning stage retains both candidates.
  EXPECT_EQ(rows(query, params), (Rows{{1}}));
  EXPECT_EQ(rows("MATCH(t:Tag)<-[:HASTAG]-(m:Message)-[:CREATOR]->(p:Person) "
                "WITH t,p,COUNT(m) AS n WITH p,MAX(n) AS n "
                "ORDER BY n DESC,p.id LIMIT 2 RETURN p.id ORDER BY p.id"),
            (Rows{{1}, {2}}));
  replayGeneratedPrefixes(query, params);
  params.insert_or_assign("minimum", neug::execution::Value::CreateValue(int64_t{2}));
  replayGeneratedPrefixes(query, params);
}

TEST_F(ExtendedIndexExecution, Bi7GroupedZeroTestEqualsAnAntiExistenceFilter) {
  for (auto id : {1, 2, 3})
    run("CREATE (:Tag {id:" + std::to_string(id) + "})");
  for (auto id : {10, 11, 100})
    run("CREATE (:Message {id:" + std::to_string(id) + "})");
  link("Message", 100, "HASTAG", "Tag", 1);
  for (auto id : {10, 11}) {
    link("Message", id, "REPLYOF", "Message", 100);
    link("Message", id, "HASTAG", "Tag", 2);
  }
  link("Message", 10, "HASTAG", "Tag", 3);
  link("Message", 11, "HASTAG", "Tag", 1);
  const std::string prefix =
      "MATCH (tag:Tag {id:1}) "
      "MATCH (c:Message)-[:REPLYOF]->(m:Message)-[:HASTAG]->(tag) "
      "MATCH (c)-[:HASTAG]->(related:Tag) ";
  auto original = rows(
      prefix + "MATCH (c)-[:HASTAG]->(ct:Tag) "
               "WITH tag,related,c,SUM(CASE WHEN ct.id=tag.id THEN 1 ELSE 0 "
               "END) AS originalTagCount WHERE originalTagCount=0 "
               "RETURN related.id AS id,COUNT(DISTINCT c) AS n ORDER BY id");
  auto normalized = rows(prefix + "WHERE NOT (c)-[:HASTAG]->(tag) "
                                 "RETURN related.id AS id,COUNT(DISTINCT c) "
                                 "AS n ORDER BY id");
  EXPECT_EQ(original, normalized);
  EXPECT_EQ(original, (Rows{{2, 1}, {3, 1}}));
}

TEST_F(ExtendedIndexExecution, RecursiveRootMappingAllowsManySourcesPerRoot) {
  for (auto id : {10, 20})
    run("CREATE (:Post {id:" + std::to_string(id) + "})");
  for (auto id : {1, 2, 3})
    run("CREATE (:Message {id:" + std::to_string(id) + "})");
  link("Message", 1, "REPLYOF", "Post", 10);
  link("Message", 2, "REPLYOF", "Message", 1);
  link("Message", 3, "REPLYOF", "Post", 10);
  for (auto id : {1, 2, 3})
    link("Message", id, "ROOT", "Post", 10);
  for (auto id : {10, 20})
    link("Post", id, "ROOT", "Post", id);
  const std::string recursive =
      "MATCH (m:Message:Post)-[:REPLYOF*0..5]->(p:Post) ";
  const std::string mapped =
      "MATCH (m:Message:Post)-[:ROOT]->(p:Post) ";
  EXPECT_EQ(rows(recursive + "RETURN m.id AS sourceId,p.id AS rootId "
                            "ORDER BY sourceId,rootId"),
            rows(mapped + "RETURN m.id AS sourceId,p.id AS rootId "
                          "ORDER BY sourceId,rootId"));
  EXPECT_EQ(rows(recursive + "RETURN p.id AS id,COUNT(*) AS n ORDER BY id"),
            (Rows{{10, 4}, {20, 1}}));
  // Removing inverse uniqueness is safe. Removing path uniqueness is not:
  // this additional edge creates a second witness for the same endpoint pair.
  link("Message", 2, "REPLYOF", "Post", 10);
  EXPECT_EQ(rows(recursive + "RETURN COUNT(*)"), (Rows{{6}}));
  EXPECT_EQ(rows(mapped + "RETURN COUNT(*)"), (Rows{{5}}));
  EXPECT_EQ(rows(recursive + "RETURN DISTINCT m.id AS sourceId,p.id AS rootId "
                            "ORDER BY sourceId,rootId"),
            rows(mapped + "RETURN DISTINCT m.id AS sourceId,p.id AS rootId "
                          "ORDER BY sourceId,rootId"));
}

TEST_F(ExtendedIndexExecution, ParameterInstancesKeepDateBoundariesAndNulls) {
  run("CREATE (:Message {id:1,creationDate:TIMESTAMP('2020-01-01 00:00:00')})");
  run("CREATE (:Message {id:2,creationDate:TIMESTAMP('2020-01-02 00:00:00')})");
  run("CREATE (:Message {id:3,creationDate:TIMESTAMP('2020-01-03 00:00:00')})");
  run("CREATE (:Message {id:4})");
  auto parameterized = [&](const std::string& start, const std::string& end) {
    neug::execution::ParamsMap params;
    params.emplace("start", neug::execution::Value::CreateValue(neug::DateTime(start)));
    params.emplace("until", neug::execution::Value::CreateValue(neug::DateTime(end)));
    return rows("MATCH (m:Message) WITH m,CASE WHEN m.id=4 THEN NULL ELSE "
                "m.creationDate END AS created WHERE $start<=created AND "
                "created<$until RETURN COUNT(m)", params);
  };
  EXPECT_EQ(parameterized("2020-01-01 00:00:00", "2020-01-03 00:00:00"),
            rows("MATCH (m:Message) WITH m,CASE WHEN m.id=4 THEN NULL ELSE "
                 "m.creationDate END AS created "
                 "WHERE TIMESTAMP('2020-01-01 00:00:00')<=created "
                 "AND created<TIMESTAMP('2020-01-03 00:00:00') "
                 "RETURN COUNT(m)"));
  EXPECT_EQ(parameterized("2020-01-01 00:00:00", "2020-01-03 00:00:00"),
            (Rows{{2}}));
  EXPECT_EQ(parameterized("2020-01-02 00:00:00", "2020-01-03 00:00:00"),
            (Rows{{1}}));
}

TEST_F(ExtendedIndexExecution, CyclicPairSummaryKeepsDistinctWitnesses) {
  for (auto id : {1, 2, 3, 4})
    run("CREATE (:Person {id:" + std::to_string(id) + "})");
  for (auto id : {1, 2}) {
    run("CREATE (:Tag {id:" + std::to_string(id) + ",name:'topic'})");
    link("Person", 1, "INTEREST", "Tag", id);
    link("Person", 2, "INTEREST", "Tag", id);
  }
  for (auto friendId : {3, 4}) {
    link("Person", 1, "KNOWS", "Person", friendId);
    link("Person", friendId, "KNOWS", "Person", 2);
  }
  const std::string pattern =
      "MATCH (t:Tag {name:'topic'})<-[:INTEREST]-(a:Person)-[:KNOWS]-"
      "(m:Person)-[:KNOWS]-(b:Person)-[:INTEREST]->(t) ";
  const std::string cycle =
      pattern + "WHERE a.id<>b.id AND NOT (a)-[:KNOWS]-(b) ";
  EXPECT_EQ(rows(pattern + "WHERE a.id<>b.id RETURN COUNT(*)"), (Rows{{8}}));
  EXPECT_EQ(rows(pattern + "WHERE a<>b RETURN COUNT(*)"), (Rows{{8}}));
  EXPECT_EQ(rows(pattern + "WHERE a.id<>b.id AND NOT (a)-[:KNOWS]->(b) "
                          "AND NOT (b)-[:KNOWS]->(a) RETURN COUNT(*)"),
            (Rows{{8}}));
  EXPECT_EQ(rows(pattern + "WHERE a.id<>b.id WITH a,b,m "
                          "OPTIONAL MATCH (a)-[direct:KNOWS]-(b) "
                          "WITH a,b,m,COUNT(direct) AS directEdges "
                          "WHERE directEdges=0 RETURN a.id AS firstId,"
                          "b.id AS secondId,COUNT(DISTINCT m) AS n "
                          "ORDER BY firstId,secondId"),
            (Rows{{1, 2, 2}, {2, 1, 2}}));
  auto original = rows(cycle + "RETURN a.id AS firstId,b.id AS secondId,"
                              "COUNT(DISTINCT m) AS n ORDER BY firstId,secondId");
  auto normalized = rows(cycle + "WITH DISTINCT a,b,m "
                                "RETURN a.id AS firstId,b.id AS secondId,"
                                "COUNT(m) AS n ORDER BY firstId,secondId");
  EXPECT_EQ(original, normalized);
  EXPECT_EQ(original, (Rows{{1, 2, 2}, {2, 1, 2}}));
  EXPECT_NE(original, rows(cycle + "RETURN a.id AS firstId,b.id AS secondId,"
                                  "COUNT(m) AS n ORDER BY firstId,secondId"));
  replayGeneratedPrefixes(
      cycle + "RETURN a.id AS firstId,b.id AS secondId,"
              "COUNT(DISTINCT m) AS n ORDER BY firstId,secondId LIMIT 1");
  // A single directed friendship excludes the pair in both directions for the
  // undirected anti-pattern. Correlating only one endpoint would also remove
  // unrelated pairs; the earlier nonempty expectation detects that bug.
  link("Person", 1, "KNOWS", "Person", 2);
  EXPECT_TRUE(rows(cycle + "RETURN a.id AS firstId,b.id AS secondId,"
                          "COUNT(DISTINCT m) AS n ORDER BY firstId,secondId")
                  .empty());
}

TEST_F(ExtendedIndexExecution, SubqueryCorrelationUsesOnlyCurrentProjectionScope) {
  for (auto id : {1, 2, 3})
    run("CREATE (:Person {id:" + std::to_string(id) + "})");
  link("Person", 1, "KNOWS", "Person", 3);
  // The first a binding leaves scope. The later a is a new binding, and the
  // renamed x/y bindings must both survive into the correlated predicate.
  EXPECT_EQ(rows("MATCH (a:Person {id:1}) WITH a.id AS previousId "
                 "MATCH (a:Person {id:2}),(b:Person {id:3}) "
                 "WITH previousId,a AS x,b AS y WHERE NOT (x)-[:KNOWS]-(y) "
                 "RETURN previousId,x.id,y.id"),
            (Rows{{1, 2, 3}}));
  EXPECT_EQ(rows("MATCH (a:Person {id:1}),(b:Person {id:3}) "
                 "WITH a AS x,b AS y WHERE (x)-[:KNOWS]->(y) "
                 "RETURN x.id,y.id"),
            (Rows{{1, 3}}));
  EXPECT_EQ(rows("MATCH (a:Person),(b:Person) WITH a AS x,b AS y "
                 "WHERE (x)-[:KNOWS]->(y) RETURN x.id,y.id"),
            (Rows{{1, 3}}));
  EXPECT_EQ(rows("MATCH (a:Person {id:1}) WITH a AS a,a AS x,a.id+1 AS n "
                 "WITH a AS a,x AS x,x AS y,n AS n "
                 "RETURN a.id AS aid,x.id AS xid,y.id AS yid,n"),
            (Rows{{1, 1, 1, 2}}));
  auto repeated = connection->Query(
      "MATCH (a:Person {id:1}) RETURN a AS firstNode,a AS secondNode");
  ASSERT_TRUE(repeated);
  ASSERT_EQ(repeated.value().response().arrays_size(), 2);
  EXPECT_EQ(repeated.value().response().arrays(0).SerializeAsString(),
            repeated.value().response().arrays(1).SerializeAsString());
}

TEST_F(ExtendedIndexExecution, ComposedScoresRetainEachOptionalAggregationStage) {
  run("CREATE (:Person {id:1,score:102,friendsScore:1})");
  run("CREATE (:Person {id:2,score:1,friendsScore:102})");
  run("CREATE (:Person {id:3,score:0,friendsScore:0})");
  run("CREATE (:Tag {id:1,name:'topic'})");
  link("Person", 1, "INTEREST", "Tag", 1);
  link("Person", 1, "KNOWS", "Person", 2);
  for (auto id : {10, 11, 20}) {
    run("CREATE (:Message {id:" + std::to_string(id) +
        ",creationDate:TIMESTAMP('2020-01-02 00:00:00')})");
    link("Message", id, "CREATOR", "Person", id == 20 ? 2 : 1);
    link("Message", id, "HASTAG", "Tag", 1);
  }
  const std::string computation =
      "MATCH (p:Person) OPTIONAL MATCH (p)-[i:INTEREST]->(:Tag {id:1}) "
      "WITH p,COUNT(DISTINCT i) AS interestCount "
      "WITH p,100*interestCount AS interest "
      "OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message)-[:HASTAG]->(:Tag {id:1}) "
      "WHERE TIMESTAMP('2020-01-01 00:00:00')<m.creationDate "
      "AND m.creationDate<TIMESTAMP('2020-01-03 00:00:00') "
      "WITH p,interest,COUNT(DISTINCT m) AS messageCount "
      "WITH p,interest+messageCount AS score WHERE score>0 "
      "OPTIONAL MATCH (p)-[:KNOWS]-(f:Person) "
      "OPTIONAL MATCH (f)-[fi:INTEREST]->(:Tag {id:1}) "
      "WITH p,score,f,COUNT(DISTINCT fi) AS friendInterestCount "
      "WITH p,score,f,100*friendInterestCount AS friendInterest "
      "OPTIONAL MATCH (f)<-[:CREATOR]-(fm:Message)-[:HASTAG]->(:Tag {id:1}) "
      "WHERE TIMESTAMP('2020-01-01 00:00:00')<fm.creationDate "
      "AND fm.creationDate<TIMESTAMP('2020-01-03 00:00:00') "
      "WITH p,score,f,friendInterest,COUNT(DISTINCT fm) AS friendMessageCount "
      "WITH p,score,f,friendInterest+friendMessageCount AS friendScore "
      "RETURN p.id AS id,score,SUM(friendScore) AS friendsScore ORDER BY id";
  auto original = rows(computation);
  auto recovered = rows("MATCH (p:Person) WHERE p.score>0 RETURN p.id AS id,"
                        "p.score,p.friendsScore ORDER BY id");
  EXPECT_EQ(original, recovered);
  EXPECT_EQ(original, (Rows{{1, 102, 1}, {2, 1, 102}}));
  replayGeneratedPrefixes(computation);
}

TEST_F(ExtendedIndexExecution, GeneratedPrefixesReplayFiltersOrderLimitsAndDistinct) {
  countData();
  EXPECT_EQ(rows("MATCH (p:Person) OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
                 "WITH p,COUNT(m) AS n "
                 "WITH p,n AS renamed,100/(1+n) AS score "
                 "RETURN p.id AS id,renamed,score ORDER BY id"),
            (Rows{{1, 3, 25}, {2, 2, 33}, {3, 1, 50}, {4, 0, 100}}));
  // A new aggregate over a retained graph binding is not the already-computed
  // aggregate object, even when its textual expression is identical.
  EXPECT_EQ(rows("MATCH (p:Person) WITH p,COUNT(p) AS n RETURN COUNT(p)"),
            (Rows{{4}}));
  replayGeneratedPrefixes(
      "MATCH (p:Person) OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
      "WITH p,COUNT(DISTINCT m.value) AS n WHERE n>0 "
      "RETURN p.id AS id,n ORDER BY n DESC,id LIMIT 2");
  replayGeneratedPrefixes(
      "MATCH (p:Person) OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
      "WITH p,COUNT(m) AS n WITH p,n,100/(1+n) AS score "
      "RETURN p.id AS id,n,score ORDER BY score,id SKIP 1 LIMIT 2");
  replayGeneratedPrefixes(
      "MATCH (p:Person) OPTIONAL MATCH (p)<-[:CREATOR]-(m:Message) "
      "WITH p,COUNT(m) AS n WITH DISTINCT n RETURN n ORDER BY n DESC LIMIT 2");
}
}  // namespace
