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
// Automatic full producers must survive native FILL, source writes and reload.
#include <gtest/gtest.h>
#include <algorithm>
#include <cctype>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/rewriter/computation_prefix_rewriter.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/index/computation_prefix_enumerator.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"
#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

class GeneratedWeightTransactions : public ::testing::Test {
 protected:
  using Weight = std::tuple<int64_t, int64_t, double>;
  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open weight fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    if (const auto* value = std::getenv("NEUG_DISABLE_INDEX_REWRITE")) {
      previousRewrite = value;
      hadRewrite = true;
    }
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-generated-weight-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create weight fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* query : {
        "CREATE NODE TABLE PERSON(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE COMMENT(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE POST(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE FORUM(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE ORGANISATION(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)",
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)",
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)",
        "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)",
        "CREATE REL TABLE STUDYAT(FROM PERSON TO ORGANISATION,classYear INT64)",
        "CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})",
        "CREATE(:POST {id:100}),(:FORUM {id:1000})",
        "CREATE(:COMMENT {id:11}),(:COMMENT {id:31}),(:COMMENT {id:32}),(:COMMENT {id:33}),(:COMMENT {id:34})",
        "CREATE(:ORGANISATION {id:101}),(:ORGANISATION {id:102}),(:ORGANISATION {id:103})",
        "MATCH(m:POST),(p:PERSON {id:2}) CREATE(m)-[:HASCREATOR]->(p)",
        "MATCH(f:FORUM),(p:POST) CREATE(f)-[:CONTAINEROF]->(p)"})
      execute(query);
    for (const auto& [a, b] : std::vector<std::pair<int64_t, int64_t>>{
             {1, 2}, {2, 3}, {1, 3}, {3, 4}})
      link("PERSON", a, "KNOWS", "PERSON", b);
    for (const auto& [message, author] : std::vector<std::pair<int64_t, int64_t>>{
             {11, 1}, {31, 3}, {32, 3}, {33, 3}, {34, 3}}) {
      link("COMMENT", message, "HASCREATOR", "PERSON", author);
      link("COMMENT", message, "REPLYOF", "POST", 100);
    }
    for (const auto& [person, university, year] :
         std::vector<std::tuple<int64_t, int64_t, int64_t>>{
             {1, 101, 2000}, {1, 102, 2010}, {2, 101, 2007},
             {2, 102, 2011}, {2, 103, 2014}, {3, 103, 2017}})
      execute("MATCH(p:PERSON),(u:ORGANISATION) WHERE p.id=" +
          std::to_string(person) + " AND u.id=" + std::to_string(university) +
          " CREATE(p)-[:STUDYAT {classYear:" + std::to_string(year) + "}]->(u)");
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    if (hadRewrite) setenv("NEUG_DISABLE_INDEX_REWRITE", previousRewrite.c_str(), 1);
    else unsetenv("NEUG_DISABLE_INDEX_REWRITE");
  }
  void execute(const std::string& query) {
    const auto result = connection->Query(query);
    require(static_cast<bool>(result), query +
        (result ? "" : "\n" + result.error().ToString()));
  }
  void link(const std::string& from, int64_t source, const std::string& edge,
            const std::string& to, int64_t destination) {
    execute("MATCH(a:" + from + "),(b:" + to + ") WHERE a.id=" +
        std::to_string(source) + " AND b.id=" + std::to_string(destination) +
        " CREATE(a)-[:" + edge + "]->(b)");
  }
  void install(const std::string& family, bool distinctPairs = false) {
    familyName = family;
    const auto root = std::filesystem::path(__FILE__).parent_path().parent_path().parent_path();
    std::ifstream input(root / "examples/cpp/query_templates/ldbc-bi/enumeration/computation-sources" /
                        (family + "-weight.cypher"));
    require(input.good(), "Cannot read original producer");
    std::string original{std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
    if (distinctPairs) {
      const auto optional = original.find("OPTIONAL MATCH");
      require(optional != std::string::npos, "Missing producer witness boundary");
      original.insert(optional, family == "bi20" ? "WITH DISTINCT personA,personB\n"
                                                : "WITH DISTINCT pA,pB\n");
    }
    neug::main::MetadataManager metadata;
    const auto yaml = neug::Schema::DumpToYaml(db->schema());
    require(static_cast<bool>(yaml), "Cannot export fixture schema");
    metadata.updateSchema(yaml.value());
    neug::main::ClientContext context(&metadata);
    auto parsed = neug::parser::Parser::parseQuery(original);
    neug::binder::Binder binder(&context);
    auto bound = binder.bindForIndexEnumeration(*parsed.at(0));
    neug::index::Carrier edge;
    // The parallel-edge fixture makes no unique-KNOWS assertion. Obtain the
    // generated endpoint-pair computation using a unique derived carrier, then
    // exercise native FILL's assignment of that value to each physical KNOWS.
    // The production Python normalization separately derives this seed from
    // the hash-bound original SET and is covered by its integration tests.
    edge.kind = distinctPairs ? neug::index::CarrierKind::DerivedEdge
                              : neug::index::CarrierKind::ExistingEdgeProperties;
    edge.sourceLabels = edge.destinationLabels = {"PERSON"};
    edge.relationshipType = distinctPairs ? "WEIGHT_SOURCE_PAIR" : "KNOWS";
    edge.uniqueKey = edge.coversAllKeys = edge.preservesNull = edge.preservesGroupPresence = true;
    neug::index::Constraints proof;
    if (!distinctPairs) proof.relationships = {{{"KNOWS"}, true, false, false}};
    neug::index::RecursiveConstraint recursive;
    recursive.sourceLabels = {"COMMENT", "POST"};
    recursive.destinationLabels = {"POST"};
    recursive.relationshipTypes = {"REPLYOF_COMMENT_COMMENT", "REPLYOF_COMMENT_POST"};
    recursive.lowerBound = 0;
    recursive.upperBound = std::numeric_limits<uint64_t>::max();
    recursive.finiteMatches = recursive.uniqueDestination = recursive.uniquePath = true;
    proof.recursivePaths = {recursive};
    neug::index::Limits limits;
    limits.prefixes = true;
    const auto result = neug::index::enumerateComputationPrefixes(
        original, *bound, {edge}, limits, {}, family, proof);
    require(!result.truncated, "Producer enumeration was truncated");
    const auto finalPart = bound->getSingleQuery(0)->getNumQueryParts() - 1;
    const neug::index::Candidate* complete = nullptr;
    for (const auto& use : result.uses) {
      if (use.replacedThroughPart != finalPart || use.definitions.size() != 1)
        continue;
      for (const auto& candidate : result.candidates)
        if (candidate.definitionKey == use.definitions[0] && candidate.keys.size() == 2 &&
            candidate.columns.size() == 1 && candidate.columns[0].type == "DOUBLE")
          complete = &candidate;
    }
    require(complete != nullptr, "No automatically generated complete producer");
    auto source = complete->toCypher();
    const auto finalReturn = source.rfind("\nRETURN ");
    require(finalReturn != std::string::npos, "Missing generated final projection");
    source.replace(finalReturn + 1, 6, "WITH");
    source += "\nRETURN key_0.id,key_1.id,value_0,true";
    execute("ALTER TABLE KNOWS ADD generated_value DOUBLE");
    execute("ALTER TABLE KNOWS ADD generated_present BOOL DEFAULT false");
    fillStatement = "FILL KNOWS(generated_value,generated_present) FROM (" + source + ")";
    execute(fillStatement);
    db->RefreshFillRegistry();

    // Project scalar identities from the untouched original computation. The
    // source comparison cannot read our materialized properties implicitly.
    const auto projection = original.rfind("RETURN ");
    require(projection != std::string::npos, "Missing original projection");
    original.replace(projection, 6, "WITH");
    while (!original.empty() && (std::isspace(static_cast<unsigned char>(original.back())) || original.back() == ';'))
      original.pop_back();
    const auto first = family == "bi20" ? "personA" : "pA";
    const auto second = family == "bi20" ? "personB" : "pB";
    const auto value = family == "bi15" ? "weight" : family == "bi19" ? "weight_bi19" : "bi20_weight";
    originalRead = original + "\nRETURN " + first + ".id AS sourceId," + second +
        ".id AS targetId," + value + " AS weight ORDER BY sourceId,targetId";
    mandatoryRead = originalRead;
    const auto optional = mandatoryRead.find("OPTIONAL MATCH");
    require(optional != std::string::npos, "Producer has no OPTIONAL boundary");
    mandatoryRead.replace(optional, std::string("OPTIONAL MATCH").size(), "MATCH");
  }
  std::vector<Weight> weights(const std::string& query, bool presence) {
    const auto result = connection->Query(query, "read");
    require(static_cast<bool>(result), result ? "" : result.error().ToString());
    const auto& response = result.value().response();
    std::vector<Weight> rows;
    for (size_t i = 0; i < response.row_count(); ++i) {
      rows.emplace_back(response.arrays(0).int64_array().values(i),
                        response.arrays(1).int64_array().values(i),
                        response.arrays(2).double_array().values(i));
      if (presence) {
        EXPECT_TRUE(response.arrays(3).bool_array().values(i));
      }
    }
    return rows;
  }
  void check(double firstWeight) {
    SCOPED_TRACE(familyName + " check " + std::to_string(++checkSequence));
    const auto expected = weights(originalRead, false);
    const auto actual = weights("MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,"
        "b.id AS targetId,k.generated_value,k.generated_present ORDER BY sourceId,targetId", true);
    // All producers preserve the four KNOWS keys, even with no optional
    // witnesses. Independent cardinality catches a shared visibility failure
    // in both the original query and the materialized read.
    ASSERT_EQ(expected.size(), 4);
    ASSERT_EQ(expected.size(), actual.size());
    for (size_t i = 0; i < expected.size(); ++i) {
      EXPECT_EQ(std::get<0>(expected[i]), std::get<0>(actual[i]));
      EXPECT_EQ(std::get<1>(expected[i]), std::get<1>(actual[i]));
      EXPECT_DOUBLE_EQ(std::get<2>(expected[i]), std::get<2>(actual[i]));
    }
    EXPECT_EQ(std::get<0>(actual[0]), 1);
    EXPECT_EQ(std::get<1>(actual[0]), 2);
    EXPECT_DOUBLE_EQ(std::get<2>(actual[0]), firstWeight);
    const auto mandatory = weights(mandatoryRead, false);
    // Different SQL text prevents the disabled-query cache from masking an
    // unsafe rewrite. The mandatory variant must not acquire padded groups.
    struct RestoreDisabled {
      ~RestoreDisabled() { setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1); }
    } restore;
    unsetenv("NEUG_DISABLE_INDEX_REWRITE");
    EXPECT_EQ(weights("/* implicit producer check */\n" + originalRead, false), expected);
    EXPECT_EQ(weights("/* implicit mandatory check */\n" + mandatoryRead, false), mandatory);
  }
  void transaction(const std::function<void(neug::UpdateTransaction&)>& action, bool commit = true) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      action(txn);
      if (commit) require(txn.Commit(), "Weight transaction commit failed");
      else txn.Abort();
      // Direct sessions are valid without starting the HTTP listener. Stop
      // must still hand the committed clock back to subsequent AP reads.
      service->Stop();
    }
    connection = db->Connect();
  }
  void edgeWrite(const std::string& from, int64_t source, const std::string& edge,
                 const std::string& to, int64_t destination, bool remove,
                 const std::vector<neug::Property>& values = {}, bool commit = true) {
    transaction([&](auto& txn) {
      const auto a = txn.schema().get_vertex_label_id(from);
      const auto b = txn.schema().get_vertex_label_id(to);
      const auto e = txn.schema().get_edge_label_id(edge);
      neug::vid_t x, y;
      require(txn.GetVertexIndex(a, neug::Property::from_int64(source), x), "Missing source");
      require(txn.GetVertexIndex(b, neug::Property::from_int64(destination), y), "Missing destination");
      require(remove ? txn.DeleteEdges(a, x, b, y, e) : txn.AddEdge(a, x, b, y, e, values),
              "Source edge mutation failed");
    }, commit);
  }
  void year(int64_t person, int64_t university, int64_t value, bool commit) {
    transaction([&](auto& txn) {
      const auto a = txn.schema().get_vertex_label_id("PERSON");
      const auto b = txn.schema().get_vertex_label_id("ORGANISATION");
      neug::vid_t x, y;
      require(txn.GetVertexIndex(a, neug::Property::from_int64(person), x), "Missing person");
      require(txn.GetVertexIndex(b, neug::Property::from_int64(university), y), "Missing university");
      require(txn.UpdateEdgeProperty(a, x, b, y, txn.schema().get_edge_label_id("STUDYAT"),
              0, neug::Property::from_int64(value)), "Study year update failed");
    }, commit);
  }
  void addReplyComment(int64_t message) {
    transaction([&](auto& txn) {
      const auto comment = txn.schema().get_vertex_label_id("COMMENT");
      const auto person = txn.schema().get_vertex_label_id("PERSON");
      const auto post = txn.schema().get_vertex_label_id("POST");
      neug::vid_t created, author, parent;
      require(txn.AddVertex(comment, neug::Property::from_int64(message), {}, created),
              "Cannot add transactional comment");
      require(txn.GetVertexIndex(person, neug::Property::from_int64(1), author), "Missing author");
      require(txn.GetVertexIndex(post, neug::Property::from_int64(100), parent), "Missing parent");
      require(txn.AddEdge(comment, created, person, author,
                         txn.schema().get_edge_label_id("HASCREATOR"), {}), "Cannot add creator");
      require(txn.AddEdge(comment, created, post, parent,
                         txn.schema().get_edge_label_id("REPLYOF"), {}), "Cannot add reply");
    });
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    open();
  }
  void installTerminal(const std::string& family) {
    link("PERSON", 1, "KNOWS", "PERSON", 2);
    link("PERSON", 2, "KNOWS", "PERSON", 3);
    install(family, true);
    terminalProperty = family == "bi15" ? "weight" : family == "bi19" ? "weight_bi19" : "bi20_weight";
    execute("ALTER TABLE KNOWS ADD " + terminalProperty + " DOUBLE DEFAULT -901.0");
    const auto root = std::filesystem::path(__FILE__).parent_path().parent_path().parent_path();
    const auto folder = family == "bi15" ? "bi15a" : family == "bi19" ? "bi19a" : "bi20";
    std::ifstream input(root / "examples/cpp/query_templates/ldbc-bi" / folder / "baseline_weight.cypher");
    require(input.good(), "Cannot read original terminal SET");
    terminalUpdate.assign(std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>());

    // Demand a complete source proof for each actual BI SET, independently of
    // whether a tiny fixture's cost model elects to use that alternative.
    neug::main::MetadataManager metadata;
    const auto yaml = neug::Schema::DumpToYaml(db->schema());
    require(static_cast<bool>(yaml), "Cannot export terminal fixture schema");
    metadata.updateSchema(yaml.value());
    neug::main::ClientContext context(&metadata);
    auto fill = neug::parser::Parser::parseQuery(fillStatement);
    neug::binder::Binder fillBinder(&context);
    fillBinder.bind(*fill.at(0));
    const auto entries = context.getCatalog()->getExtendedIndexEntries(context.getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    for (const auto* entry : entries)
      context.getCatalog()->markExtendedIndexReady(entry->getName());
    auto parsed = neug::parser::Parser::parseQuery(terminalUpdate);
    neug::binder::Binder binder(&context);
    binder.setAllowIndexRewrite(false);
    auto bound = binder.bind(*parsed.at(0));
    binder.setAllowIndexRewrite(true);
    binder.setIndexRewriteReplay({});
    unsetenv("NEUG_DISABLE_INDEX_REWRITE");
    neug::binder::rewriteComputationPrefixes(*bound, context, &binder);
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    ASSERT_FALSE(binder.getIndexRewriteNextChoices().empty()) << family;
  }
  void checkTerminal(double firstWeight) {
    SCOPED_TRACE(familyName + " terminal check " + std::to_string(++checkSequence));
    const auto read = "MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,"
                     "b.id AS targetId,k." + terminalProperty + " ORDER BY sourceId,targetId";
    execute("MATCH()-[k:KNOWS]->() SET k." + terminalProperty + "=-901.0");
    execute("/* original physical-carrier baseline */\n" + terminalUpdate);
    const auto expected = weights(read, false);
    ASSERT_EQ(expected.size(), 6u);
    EXPECT_DOUBLE_EQ(std::get<2>(expected[0]), firstWeight);
    execute("MATCH()-[k:KNOWS]->() SET k." + terminalProperty + "=-902.0");
    unsetenv("NEUG_DISABLE_INDEX_REWRITE");
    execute("/* automatic terminal SET source read */\n" + terminalUpdate);
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    const auto actual = weights(read, false);
    const auto materialized = weights("MATCH(a:PERSON)-[k:KNOWS]->(b:PERSON) RETURN a.id AS sourceId,"
        "b.id AS targetId,k.generated_value,k.generated_present ORDER BY sourceId,targetId", true);
    ASSERT_EQ(actual.size(), 6u);
    ASSERT_EQ(materialized.size(), expected.size());
    for (size_t i = 0; i < expected.size(); ++i) {
      EXPECT_EQ(std::get<0>(expected[i]), std::get<0>(actual[i]));
      EXPECT_EQ(std::get<1>(expected[i]), std::get<1>(actual[i]));
      EXPECT_DOUBLE_EQ(std::get<2>(expected[i]), std::get<2>(actual[i]));
      EXPECT_DOUBLE_EQ(std::get<2>(expected[i]), std::get<2>(materialized[i]));
    }
    EXPECT_EQ(std::count_if(actual.begin(), actual.end(), [](const auto& row) {
      return std::get<0>(row) == 1 && std::get<1>(row) == 2;
    }), 2);
    EXPECT_EQ(std::count_if(actual.begin(), actual.end(), [](const auto& row) {
      return std::get<0>(row) == 2 && std::get<1>(row) == 3;
    }), 2);
  }
  void terminalReplyLifecycle(const std::string& family, double initial, double absent) {
    installTerminal(family);
    checkTerminal(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true, {}, false);
    checkTerminal(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true);
    checkTerminal(absent);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, false);
    checkTerminal(initial);
    reopen();
    checkTerminal(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true);
    checkTerminal(absent);
  }
  void replyLifecycle(const std::string& family, double initial, double absent) {
    install(family);
    check(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true, {}, false);
    check(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true);
    check(absent);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, false);
    check(initial);
    if (family == "bi15") {
      edgeWrite("FORUM", 1000, "CONTAINEROF", "POST", 100, true);
      check(absent);
      edgeWrite("FORUM", 1000, "CONTAINEROF", "POST", 100, false);
      check(initial);
    }
    reopen();
    check(initial);
    edgeWrite("COMMENT", 11, "REPLYOF", "POST", 100, true);
    check(absent);
  }
  bool hadRewrite = false;
  size_t checkSequence = 0;
  std::string previousRewrite, directory, originalRead, mandatoryRead, familyName;
  std::string fillStatement, terminalUpdate, terminalProperty;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};

TEST_F(GeneratedWeightTransactions, ReciprocalOptionalSumForumEligibilityAbortAndReopen) {
  replyLifecycle("bi15", 0.5, 1.0);
}
TEST_F(GeneratedWeightTransactions, RoundedCountSentinelAbortAndReopen) {
  replyLifecycle("bi19", 39.0, 10000000000000.0);
}
TEST_F(GeneratedWeightTransactions, MinimumPropertyUpdatesFallbackAbortAndReopen) {
  install("bi20");
  check(2.0);
  year(1, 102, 2001, false);
  check(2.0);
  year(1, 102, 2001, true);
  check(8.0);
  edgeWrite("PERSON", 1, "STUDYAT", "ORGANISATION", 101, true);
  check(11.0);
  edgeWrite("PERSON", 1, "STUDYAT", "ORGANISATION", 102, true);
  check(10000000000000.0);
  edgeWrite("PERSON", 1, "STUDYAT", "ORGANISATION", 102, false,
            {neug::Property::from_int64(2010)});
  check(2.0);
  reopen();
  check(2.0);
  year(2, 102, 2013, true);
  check(4.0);
}
TEST_F(GeneratedWeightTransactions, NewVertexAndAlternatingWriteClocksSurviveReopen) {
  install("bi15");
  check(0.5);
  addReplyComment(12);
  check(1.0 / 3.0);
  execute("MATCH(c:COMMENT {id:11})-[e:REPLYOF]->(:POST) DELETE e");
  check(0.5);
  edgeWrite("COMMENT", 12, "REPLYOF", "POST", 100, true, {}, false);
  check(0.5);
  reopen();
  check(0.5);
  edgeWrite("COMMENT", 12, "REPLYOF", "POST", 100, true);
  check(1.0);
  link("COMMENT", 11, "REPLYOF", "POST", 100);
  check(0.5);
}
TEST_F(GeneratedWeightTransactions, OriginalReciprocalSetPreservesParallelEdgesAndTransactions) {
  terminalReplyLifecycle("bi15", 0.5, 1.0);
}
TEST_F(GeneratedWeightTransactions, OriginalRoundedCountSetPreservesParallelEdgesAndTransactions) {
  terminalReplyLifecycle("bi19", 39.0, 10000000000000.0);
}
TEST_F(GeneratedWeightTransactions, OriginalMinimumSetPreservesParallelEdgesAndPropertyUpdates) {
  installTerminal("bi20");
  checkTerminal(2.0);
  year(1, 102, 2001, false);
  checkTerminal(2.0);
  year(1, 102, 2001, true);
  checkTerminal(8.0);
  edgeWrite("PERSON", 1, "STUDYAT", "ORGANISATION", 101, true);
  checkTerminal(11.0);
  reopen();
  checkTerminal(11.0);
  year(2, 102, 2013, true);
  checkTerminal(13.0);
}
}  // namespace
