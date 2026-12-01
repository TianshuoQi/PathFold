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
// Collection resources must survive database initialization and metadata refresh.
#include <gtest/gtest.h>
#include <cstdlib>
#include <filesystem>
#include <memory>
#include <optional>
#include <string>
#include <unistd.h>
#include "neug/neug.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_registry.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/compiler/storage/stats_manager.h"
#include "../../examples/cpp/statistics_collection_options.h"
namespace {
std::optional<neug::DegreeStatisticsLimits> parse(const char* input) {
  rapidjson::Document doc;
  doc.Parse(input);
  if (doc.HasParseError()) throw std::invalid_argument("Invalid JSON");
  return neug::tools::statisticsCollectionLimits(doc);
}
TEST(StatisticsCollectionOptions, MissingKeepsDefaultAndExplicitZeroIsBounded) {
  EXPECT_FALSE(parse("{}"));
  const auto normal = parse(R"({"statistics_collection_limits":{}})");
  ASSERT_TRUE(normal);
  EXPECT_EQ(normal->vertex_slots, 20'000'000);
  EXPECT_EQ(normal->edge_visits, 25'000'000);
  EXPECT_EQ(normal->pair_vertex_visits, 40'000'000);
  EXPECT_EQ(normal->property_vertex_visits, 0);
  EXPECT_EQ(normal->property_max_distinct_values, 65'536);
  const auto zero = parse(R"({"statistics_collection_limits":{"edge_visits":0}})");
  ASSERT_TRUE(zero);
  EXPECT_EQ(zero->edge_visits, 0);
  EXPECT_EQ(zero->vertex_slots, normal->vertex_slots);
}
TEST(StatisticsCollectionOptions, RejectsInvalidAndDuplicateOptionsBeforeOpen) {
  for (const auto* value : {
      R"({"statistics_collection_limits":null})",
      R"({"statistics_collection_limits":{"edge_visits":true}})",
      R"({"statistics_collection_limits":{"edge_visits":-1}})",
      R"({"statistics_collection_limits":{"edge_visits":1.0}})",
      R"({"statistics_collection_limits":{"edge_visits":18446744073709551616}})",
      R"({"statistics_collection_limits":{"unexpected":1}})",
      R"({"statistics_collection_limits":{"edge_visits":1,"edge_visits":2}})",
      R"({"statistics_collection_limits":{},"statistics_collection_limits":{}})"}) {
    EXPECT_THROW(parse(value), std::invalid_argument) << value;
  }
}
class StatisticsCollectionConfig : public ::testing::Test {
 protected:
  void SetUp() override {
    const auto* configured = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(configured ? configured : "/tmp") /
                    "neug-statistics-config-XXXXXX").string();
    ASSERT_NE(mkdtemp(pattern.data()), nullptr);
    path = pattern;
  }
  void TearDown() override {
    close();
    if (!path.empty()) std::filesystem::remove_all(path);
  }
  void open(neug::DegreeStatisticsLimits limits) {
    db = std::make_unique<neug::NeugDB>();
    neug::NeugDBConfig config(path, 1);
    config.degree_statistics_limits = limits;
    config.checkpoint_on_close = true;
    config.compact_on_close = config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    ASSERT_TRUE(db->Open(config));
    connection = db->Connect();
  }
  void close() {
    connection.reset();
    if (db) db->Close();
    db.reset();
  }
  void execute(const std::string& cypher) {
    auto result = connection->Query(cypher);
    ASSERT_TRUE(result) << (result ? "" : result.error().ToString());
  }
  std::optional<neug::storage::EndpointDegreeStatistics> observed() {
    // The registry is bound per operation; read this database's own planner metadata.
    auto* planner = dynamic_cast<neug::GOptPlanner*>(db->GetPlanner().get());
    if (planner == nullptr) return std::nullopt;
    neug::main::ClientContext context(planner->getMetadataManager());
    auto* catalog = context.getCatalog();
    const auto node = catalog->getTableCatalogEntry(context.getTransaction(), "P")->getTableID();
    const auto rel = catalog->getTableCatalogEntry(context.getTransaction(), "R")->getTableID();
    return context.getStatsManager()->getEndpointDegreeStatistics(
        {rel, node, neug::common::RelDataDirection::FWD});
  }
  void populate() {
    execute("CREATE NODE TABLE P(id INT64 PRIMARY KEY, degree INT64 DEFAULT 0)");
    execute("CREATE REL TABLE R(FROM P TO P)");
    execute("CREATE (:P{id:1}),(:P{id:2}),(:P{id:3})");
    execute("MATCH(a:P{id:1}),(b:P{id:2}) CREATE(a)-[:R]->(b),(a)-[:R]->(b)");
  }
  std::string path;
  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
};
TEST_F(StatisticsCollectionConfig, ZeroRemainsUnknownAfterDDLAndWrites) {
  open({0,0,0}); populate();
  ASSERT_FALSE(HasFatalFailure());
  EXPECT_FALSE(observed());
  // Prove that unknown is caused by the selected resource policy, not an
  // absent graph or an observed zero: the same graph has endpoint statistics.
  rapidjson::Document raw;
  raw.Parse(db->graph().get_statistics_json().c_str());
  ASSERT_FALSE(raw.HasParseError());
  EXPECT_EQ(raw["degree_statistics"]["endpoints"].Size(), 2);
  execute("CREATE REL TABLE S(FROM P TO P)");
  EXPECT_FALSE(observed());
}
TEST_F(StatisticsCollectionConfig, ExplicitPolicyAppliesAtReopenAndRefresh) {
  open({0,0,0}); populate();
  ASSERT_FALSE(HasFatalFailure()); close();
  open({64,64,256});
  auto degree = observed(); ASSERT_TRUE(degree); EXPECT_EQ(degree->edge_count, 2);
  execute("CREATE REL TABLE S(FROM P TO P)");
  degree = observed(); ASSERT_TRUE(degree); EXPECT_EQ(degree->edge_count, 2);
  execute("MATCH(a:P{id:2}),(b:P{id:3}) CREATE(a)-[:R]->(b)");
  degree = observed(); ASSERT_TRUE(degree); EXPECT_EQ(degree->edge_count, 3);
  execute("FILL P(degree) FROM (MATCH(a:P)-[:R]->(b:P) RETURN a.id,count(*))");
  degree = observed(); ASSERT_TRUE(degree); EXPECT_EQ(degree->edge_count, 3);
}
TEST_F(StatisticsCollectionConfig, DerivedTypesCannotEvictAlreadyBudgetedBaseEvidence) {
  open({6,4,9}); populate();
  ASSERT_FALSE(HasFatalFailure());
  auto before = observed(); ASSERT_TRUE(before); EXPECT_EQ(before->edge_count, 2);
  execute("CREATE REL TABLE S(FROM P TO P)");
  execute("MATCH(a:P{id:1}),(b:P{id:3}) CREATE(a)-[:S]->(b)");
  auto after = observed(); ASSERT_TRUE(after); EXPECT_EQ(after->edge_count, before->edge_count);
  // Only base R's two endpoints fit. Completeness for derived S is not claimed.
  rapidjson::Document raw;
  raw.Parse(db->graph().get_statistics_json({6,4,9}).c_str());
  ASSERT_FALSE(raw.HasParseError());
  EXPECT_FALSE(raw["degree_statistics"]["complete"].GetBool());
}

TEST_F(StatisticsCollectionConfig, PropertyFrequenciesKeepVisibleTypedConditionalDegrees) {
  open({128,128,512,128,4});
  execute("CREATE NODE TABLE P(id INT64 PRIMARY KEY, colour STRING, marker INT64)");
  execute("CREATE NODE TABLE Q(id INT64 PRIMARY KEY, colour STRING)");
  execute("CREATE REL TABLE R(FROM P TO P)");
  execute("CREATE (:P{id:1,colour:'x',marker:1}),(:P{id:2,colour:'x',marker:2}),"
          "(:P{id:3,colour:'y',marker:3}),(:P{id:4,colour:'deleted',marker:4}),(:Q{id:1,colour:'x'})");
  execute("MATCH(a:P{id:1}),(b:P{id:2}) CREATE(a)-[:R]->(b),(a)-[:R]->(b)");
  execute("MATCH(a:P{id:2}),(b:P{id:3}) CREATE(a)-[:R]->(b)");
  execute("MATCH(p:P{id:4}) DELETE p");
  ASSERT_FALSE(HasFatalFailure());
  const auto collect = [&](neug::DegreeStatisticsLimits limits) {
    rapidjson::Document raw;
    raw.Parse(db->graph().get_statistics_json(limits).c_str());
    return raw;
  };
  auto raw = collect({128,128,512,128,4});
  ASSERT_FALSE(raw.HasParseError());
  const rapidjson::Value* histogram = nullptr;
  for (const auto& prop : raw["property_statistics"]["properties"].GetArray())
    if (std::string(prop["vertex_type"].GetString()) == "P" &&
        std::string(prop["property"].GetString()) == "colour") histogram = &prop;
  ASSERT_NE(histogram, nullptr);
  EXPECT_EQ((*histogram)["vertex_count"].GetUint64(), 3);
  EXPECT_EQ((*histogram)["null_count"].GetUint64(), 0);
  ASSERT_EQ((*histogram)["values"].Size(), 2);
  const auto& x = (*histogram)["values"][0];
  EXPECT_EQ(std::string(x["value"].GetString()), "x");
  EXPECT_EQ(x["count"].GetUint64(), 2);
  bool found = false;
  for (const auto& endpoint : x["endpoint_degrees"].GetArray())
    if (std::string(endpoint["direction"].GetString()) == "OUT") {
      found = true;
      EXPECT_EQ(endpoint["edge_count"].GetUint64(), 3);
      EXPECT_EQ(endpoint["nonzero_vertex_count"].GetUint64(), 2);
      EXPECT_EQ(endpoint["max_degree"].GetUint64(), 2);
      EXPECT_EQ(endpoint["degree_square_sum"].GetUint64(), 5);
    }
  EXPECT_TRUE(found);
  for (const auto limits : {neug::DegreeStatisticsLimits{128,128,512,2,4},
                            neug::DegreeStatisticsLimits{128,128,512,128,1}}) {
    auto capped = collect(limits);
    for (const auto& prop : capped["property_statistics"]["properties"].GetArray())
      EXPECT_NE(std::string(prop["vertex_type"].GetString()), "P");
  }
  auto disabled = collect({128,128,512});
  EXPECT_TRUE(disabled["property_statistics"]["properties"].Empty());
}
}  // namespace
