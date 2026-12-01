/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include <gtest/gtest.h>
#include <filesystem>
#include <rapidjson/document.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/storage/stats_manager.h"
#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/gopt/g_constants.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/utils/property/types.h"
#include "neug/utils/yaml_utils.h"
#include "../test_paths.h"

namespace neug {

class PropertyGraphLogicalDeleteTest : public ::testing::Test {
 protected:
  void SetUp() override {
    test_dir_ =
        (::neug::test::tmp_root() + "/property_graph_logical_delete_test_") +
        std::to_string(
            std::chrono::steady_clock::now().time_since_epoch().count());
    if (std::filesystem::exists(test_dir_)) {
      std::filesystem::remove_all(test_dir_);
    }
    std::filesystem::create_directories(test_dir_);
    graph_.Open(test_dir_, 1);
  }

  void TearDown() override {
    if (std::filesystem::exists(test_dir_)) {
      std::filesystem::remove_all(test_dir_);
    }
  }

  void PrepareDegreeBudgetGraph() {
    const std::vector<std::tuple<DataType, std::string, Property>> props = {
        {DataTypeId::kInt64, "id", Property::from_int64(0)}};
    for (const auto* name : {"G", "Y"})
      ASSERT_TRUE(graph_.CreateVertexType(name, props, {"id"}).ok());
    for (const auto* name : {"R", "S"})
      ASSERT_TRUE(graph_.CreateEdgeType("G", "Y", name, {}).ok());
    const auto g = graph_.schema().get_vertex_label_id("G");
    const auto y = graph_.schema().get_vertex_label_id("Y");
    for (const auto label : {g, y})
      for (int64_t id = 0; id < 3; ++id) {
        vid_t lid;
        ASSERT_TRUE(graph_.AddVertex(label, Property::from_int64(id), {}, lid, 0).ok());
      }
    // Mutable CSR adjacency retains allocations after this helper returns.
    // Keep its allocator alive until after the fixture's graph is destroyed.
    degree_allocator_ =
        std::make_unique<Allocator>(MemoryStrategy::kMemoryOnly, "");
    const auto r = graph_.schema().get_edge_label_id("R");
    const auto s = graph_.schema().get_edge_label_id("S");
    for (const auto& [from, to] : {std::pair{0, 0}, {0, 0}, {0, 1}, {1, 1}})
      graph_.AddEdge(g, from, y, to, r, {}, 0, *degree_allocator_);
    for (const auto& [from, to] : {std::pair{0, 0}, {1, 0}, {2, 1}})
      graph_.AddEdge(g, from, y, to, s, {}, 0, *degree_allocator_);
  }

  std::unique_ptr<Allocator> degree_allocator_;
  PropertyGraph graph_;
  std::string test_dir_;
};

// Test DeleteVertexType - physically removes vertex type and data
TEST_F(PropertyGraphLogicalDeleteTest, DeleteVertexType_RemovesTypeAndData) {
  // Create a vertex type with properties
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt32, "age", Property::from_int32(0)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};
  properties.insert(properties.begin(),
                    {DataTypeId::kInt64, "id", Property::from_int64(0L)});

  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());

  // Verify vertex type exists
  EXPECT_TRUE(graph_.schema().contains_vertex_label("Person"));
  label_t v_label = graph_.schema().get_vertex_label_id("Person");
  EXPECT_EQ(graph_.schema().get_vertex_label_name(v_label), "Person");

  // Delete physically
  status = graph_.DeleteVertexType("Person");
  ASSERT_TRUE(status.ok());

  // Verify type is physically deleted (not visible in schema)
  EXPECT_FALSE(graph_.schema().contains_vertex_label("Person"));
}

// Test corner case: Create -> Delete Physical -> Create again
TEST_F(PropertyGraphLogicalDeleteTest, CreateDeletePhysicalRecreate_Succeeds) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};

  // First creation
  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());
  graph_.schema().get_vertex_label_id("Person");

  // Physical delete
  status = graph_.DeleteVertexType("Person");
  ASSERT_TRUE(status.ok());
  EXPECT_FALSE(graph_.schema().contains_vertex_label("Person"));

  // Recreate should succeed
  status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());
  label_t second_label = graph_.schema().get_vertex_label_id("Person");
  EXPECT_TRUE(graph_.schema().vertex_label_valid(second_label));

  // May get same or different label ID depending on implementation
  EXPECT_TRUE(graph_.schema().contains_vertex_label("Person"));
}

TEST_F(PropertyGraphLogicalDeleteTest,
       CreateDeleteLogicalRecreate_ActsAsRevert) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};

  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());
  label_t v_label = graph_.schema().get_vertex_label_id("Person");
  EXPECT_EQ(graph_.schema().get_vertex_label_name(v_label), "Person");

  // Logical delete
  status = graph_.DeleteVertexType("Person", true);
  ASSERT_TRUE(status.ok());

  // Trying to create again should either:
  // 1. Fail with error_on_conflict=true
  // 2. Act as revert with error_on_conflict=false

  status = graph_.CreateVertexType("Person", properties, pk_names, false);
  ASSERT_TRUE(status.ok());
}

// Test DeleteEdgeType
TEST_F(PropertyGraphLogicalDeleteTest, DeleteEdgeTypePhysical_RemovesEdgeType) {
  // Create source and destination vertex types
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)}};
  std::vector<std::string> pk_names = {"id"};

  auto status = graph_.CreateVertexType("Person", v_props, pk_names);
  ASSERT_TRUE(status.ok());
  status = graph_.CreateVertexType("Company", v_props, pk_names);
  ASSERT_TRUE(status.ok());

  // Create edge type
  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)}};
  status = graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);
  ASSERT_TRUE(status.ok());

  // Verify edge exists
  EXPECT_TRUE(graph_.schema().has_edge_label("Person", "Company", "WorksAt"));

  // Delete physically
  status = graph_.DeleteEdgeType("Person", "Company", "WorksAt");
  ASSERT_TRUE(status.ok());

  // Verify edge type is removed
  EXPECT_FALSE(graph_.schema().has_edge_label("Person", "Company", "WorksAt"));
}

// Test DeleteVertexProperties
TEST_F(PropertyGraphLogicalDeleteTest,
       DeleteVertexPropertiesPhysical_RemovesProperties) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")},
      {DataTypeId::kInt32, "age", Property::from_int32(0)}};
  std::vector<std::string> pk_names = {"id"};

  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());

  label_t v_label = graph_.schema().get_vertex_label_id("Person");
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "name"));
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "age"));

  // Delete property physically
  std::vector<std::string> delete_props = {"age"};
  status = graph_.DeleteVertexProperties("Person", delete_props);
  ASSERT_TRUE(status.ok());

  // Verify property is removed
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "name"));
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
}

// Test DeleteVertexPropertiesSoft
TEST_F(PropertyGraphLogicalDeleteTest,
       DeleteVertexPropertiesLogical_MarksPropertiesDeleted) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")},
      {DataTypeId::kInt32, "age", Property::from_int32(0)}};
  std::vector<std::string> pk_names = {"id"};

  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());

  label_t v_label = graph_.schema().get_vertex_label_id("Person");

  // Delete property logically
  std::vector<std::string> delete_props = {"age"};
  status = graph_.DeleteVertexProperties("Person", delete_props, true);
  ASSERT_TRUE(status.ok());

  // Property should be logically hidden
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "name"));
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
}

// Test RevertDeleteVertexProperties
TEST_F(PropertyGraphLogicalDeleteTest,
       RevertDeleteVertexProperties_RestoresProperties) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")},
      {DataTypeId::kInt32, "age", Property::from_int32(0)}};
  std::vector<std::string> pk_names = {"id"};

  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());

  label_t v_label = graph_.schema().get_vertex_label_id("Person");

  // Delete logically then revert
  std::vector<std::string> delete_props = {"age"};
  graph_.mutable_schema().DeleteVertexProperties("Person", delete_props, true);

  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));

  graph_.mutable_schema().RevertDeleteVertexProperties("Person", delete_props);
  // Property should be visible again
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "age"));
}

// Test DeleteEdgeProperties
TEST_F(PropertyGraphLogicalDeleteTest,
       DeleteEdgePropertiesPhysical_RemovesProperties) {
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)}};
  std::vector<std::string> pk_names = {"id"};

  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);

  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  auto status = graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);
  ASSERT_TRUE(status.ok());

  label_t src_label = graph_.schema().get_vertex_label_id("Person");
  label_t dst_label = graph_.schema().get_vertex_label_id("Company");
  label_t e_label = graph_.schema().get_edge_label_id("WorksAt");

  EXPECT_TRUE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                "years"));
  EXPECT_TRUE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                "position"));

  // Delete property physically
  std::vector<std::string> delete_props = {"position"};
  status =
      graph_.DeleteEdgeProperties("Person", "Company", "WorksAt", delete_props);
  ASSERT_TRUE(status.ok());

  EXPECT_TRUE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                "years"));
  EXPECT_FALSE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                 "position"));
}

// Test DeleteEdgePropertiesSoft
TEST_F(PropertyGraphLogicalDeleteTest,
       DeleteEdgePropertiesLogical_MarksPropertiesDeleted) {
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)}};
  std::vector<std::string> pk_names = {"id"};

  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);

  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);

  label_t src_label = graph_.schema().get_vertex_label_id("Person");
  label_t dst_label = graph_.schema().get_vertex_label_id("Company");
  label_t e_label = graph_.schema().get_edge_label_id("WorksAt");

  // Delete property logically
  std::vector<std::string> delete_props = {"position"};
  graph_.mutable_schema().DeleteEdgeProperties("Person", "Company", "WorksAt",
                                               delete_props);

  EXPECT_TRUE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                "years"));
  EXPECT_FALSE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                 "position"));
}

// Test RevertDeleteEdgeProperties
TEST_F(PropertyGraphLogicalDeleteTest,
       RevertDeleteEdgeProperties_RestoresProperties) {
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)}};
  std::vector<std::string> pk_names = {"id"};

  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);

  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);

  label_t src_label = graph_.schema().get_vertex_label_id("Person");
  label_t dst_label = graph_.schema().get_vertex_label_id("Company");
  label_t e_label = graph_.schema().get_edge_label_id("WorksAt");

  // Delete logically then revert
  std::vector<std::string> delete_props = {"position"};
  graph_.mutable_schema().DeleteEdgeProperties("Person", "Company", "WorksAt",
                                               delete_props, true);
  EXPECT_FALSE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                 "position"));
  graph_.mutable_schema().RevertDeleteEdgeProperties("Person", "Company",
                                                     "WorksAt", delete_props);
  EXPECT_TRUE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                "position"));
}

// Test corner case: Multiple logical deletes and reverts
TEST_F(PropertyGraphLogicalDeleteTest,
       MultipleLogicalDeletesAndReverts_WorksCorrectly) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")},
      {DataTypeId::kInt32, "age", Property::from_int32(0)},
      {DataTypeId::kVarchar, "email", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};

  graph_.CreateVertexType("Person", properties, pk_names);
  label_t v_label = graph_.schema().get_vertex_label_id("Person");

  // Delete age logically
  graph_.mutable_schema().DeleteVertexProperties("Person", {"age"}, true);
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "email"));

  // Delete email logically
  graph_.mutable_schema().DeleteVertexProperties("Person", {"email"}, true);
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "email"));

  // Revert age
  graph_.mutable_schema().RevertDeleteVertexProperties("Person", {"age"});
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "age"));
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "email"));

  // Revert email
  graph_.mutable_schema().RevertDeleteVertexProperties("Person", {"email"});
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "age"));
  EXPECT_TRUE(graph_.schema().vertex_has_property(v_label, "email"));
}

// Test corner case: Cannot delete primary key property
TEST_F(PropertyGraphLogicalDeleteTest, DeletePrimaryKeyProperty_ShouldFail) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};

  graph_.CreateVertexType("Person", properties, pk_names);

  EXPECT_THROW({ graph_.DeleteVertexProperties("Person", {"id"}); },
               neug::exception::Exception);
  EXPECT_THROW({ graph_.DeleteVertexProperties("Person", {"id"}); },
               neug::exception::RuntimeError);
}

// Test physical delete of properties after logical delete
TEST_F(PropertyGraphLogicalDeleteTest,
       PhysicalDeletePropertiesAfterLogicalDelete_Succeeds) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")},
      {DataTypeId::kInt32, "age", Property::from_int32(0)}};
  std::vector<std::string> pk_names = {"id"};
  graph_.CreateVertexType("Person", properties, pk_names);
  label_t v_label = graph_.schema().get_vertex_label_id("Person");
  // Logical delete property 'age'

  graph_.mutable_schema().DeleteVertexProperties("Person", {"age"}, true);
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
  // Physical delete should succeed
  auto status = graph_.DeleteVertexProperties("Person", {"age"});
  EXPECT_TRUE(status.ok()) << status.ToString();
  // Property 'age' should not exist
  EXPECT_FALSE(graph_.schema().vertex_has_property(v_label, "age"));
}

// Test physical delete of edge properties after logical delete
TEST_F(PropertyGraphLogicalDeleteTest,
       PhysicalDeleteEdgePropertiesAfterLogicalDelete_Succeeds) {
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)}};
  std::vector<std::string> pk_names = {"id"};
  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);
  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);
  label_t src_label = graph_.schema().get_vertex_label_id("Person");
  label_t dst_label = graph_.schema().get_vertex_label_id("Company");
  label_t e_label = graph_.schema().get_edge_label_id("WorksAt");
  // Logical delete edge property 'position'
  graph_.mutable_schema().DeleteEdgeProperties("Person", "Company", "WorksAt",
                                               {"position"}, true);
  EXPECT_FALSE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                 "position"));

  // Physical delete should succeed
  graph_.mutable_schema().DeleteEdgeProperties("Person", "Company", "WorksAt",
                                               {"position"});
  // Property 'position' should not exist
  EXPECT_FALSE(graph_.schema().edge_has_property(src_label, dst_label, e_label,
                                                 "position"));
}

// Test After logical deletion, the generated statistic json string does'n
// contains the Delete label and properties.
TEST_F(PropertyGraphLogicalDeleteTest,
       StatisticsAfterLogicalDelete_DoesNotContainDeletedInfo) {
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "Name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};
  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);
  graph_.CreateVertexType("Location", v_props, pk_names);
  std::vector<std::tuple<DataType, std::string, Property>> e_props_workat = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  std::vector<std::tuple<DataType, std::string, Property>> e_props_locatedat = {
      {DataTypeId::kInt32, "since", Property::from_int32(0)},
      {DataTypeId::kVarchar, "city", Property::from_string_view("string")}};
  graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props_workat);
  graph_.CreateEdgeType("Company", "Location", "LocatedAt", e_props_locatedat);
  // Logical delete vertex label
  graph_.DeleteVertexType("Person", true);
  // Logical delete edge label
  graph_.DeleteEdgeType("Person", "Company", "WorksAt", true);
  // Logical delete vertex property
  graph_.DeleteVertexProperties("Company", {"Name"});
  // Logical delete edge property
  graph_.DeleteEdgeProperties("Person", "Company", "WorksAt", {"years"});
  // Get statistics json string
  auto schema_json_ =
      neug::get_json_string_from_yaml(graph_.schema().to_yaml().value());
  EXPECT_TRUE(schema_json_);
  auto schema_json = schema_json_.value();

  LOG(INFO) << "Schema JSON: " << schema_json;
  // Check that deleted vertex label is not present
  EXPECT_EQ(schema_json.find("Person"), std::string::npos);
  // Check that deleted edge label is not present
  EXPECT_EQ(schema_json.find("WorksAt"), std::string::npos);
  // Check that deleted edge property is not present
  EXPECT_EQ(schema_json.find("years"), std::string::npos);
  EXPECT_NE(schema_json.find("Company"), std::string::npos);
  EXPECT_NE(schema_json.find("since"), std::string::npos);
  EXPECT_NE(schema_json.find("id"), std::string::npos);
}

// Test deleting primary key: should raise an error
TEST_F(PropertyGraphLogicalDeleteTest,
       DeletePrimaryKeyProperty_ShouldRaiseError) {
  std::vector<std::tuple<DataType, std::string, Property>> properties = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};
  auto status = graph_.CreateVertexType("Person", properties, pk_names);
  ASSERT_TRUE(status.ok());

  EXPECT_THROW({ graph_.DeleteVertexProperties("Person", {"id"}); },
               neug::exception::Exception);
}

TEST_F(PropertyGraphLogicalDeleteTest, TestStatistics) {
  // Insert vertex types and edge types to an empty schema, and check
  // whether the statistics are correct.
  std::vector<std::tuple<DataType, std::string, Property>> v_props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0L)},
      {DataTypeId::kVarchar, "Name", Property::from_string_view("string")}};
  std::vector<std::string> pk_names = {"id"};
  graph_.CreateVertexType("Person", v_props, pk_names);
  graph_.CreateVertexType("Company", v_props, pk_names);
  graph_.CreateVertexType("Location", v_props, pk_names);
  std::vector<std::tuple<DataType, std::string, Property>> e_props = {
      {DataTypeId::kInt32, "years", Property::from_int32(0)},
      {DataTypeId::kVarchar, "position", Property::from_string_view("string")}};
  graph_.CreateEdgeType("Person", "Company", "WorksAt", e_props);
  graph_.CreateEdgeType("Company", "Location", "LocatedAt", e_props);

  auto stats = graph_.get_statistics_json();
  LOG(INFO) << "Statistics JSON: " << stats;
  EXPECT_TRUE(stats.find("\"vertex_type_statistics\"") != std::string::npos);
  EXPECT_TRUE(stats.find("\"edge_type_statistics\"") != std::string::npos);

  graph_.DeleteVertexType("Person", true);
  graph_.DeleteVertexProperties("Company", {"Name"});
  graph_.DeleteEdgeProperties("Person", "Company", "WorksAt", {"years"});
  // Get statistics json string
  auto after_delete_stats = graph_.get_statistics_json();
  rapidjson::Document baseStats;
  baseStats.Parse(after_delete_stats.c_str());
  // The type counts are checked here; the selection synopses are covered by
  // their own tests.
  for (const char* synopsis :
       {"degree_statistics", "property_statistics", "range_statistics"}) {
    ASSERT_TRUE(baseStats.HasMember(synopsis)) << synopsis;
    baseStats.RemoveMember(synopsis);
  }
  rapidjson::StringBuffer baseBuffer;
  rapidjson::Writer<rapidjson::StringBuffer> baseWriter(baseBuffer);
  baseStats.Accept(baseWriter);
  EXPECT_EQ(std::string(baseBuffer.GetString()),
            "{\"vertex_type_statistics\":[{\"type_id\":1,\"type_name\":"
            "\"Company\",\"count\":0},{\"type_id\":2,\"type_name\":"
            "\"Location\",\"count\":0}],\"edge_type_statistics\":[{\"type_id\":"
            "1,\"type_name\":\"LocatedAt\",\"vertex_type_pair_statistics\":[{"
            "\"source_vertex\":\"Company\",\"destination_vertex\":\"Location\","
            "\"count\":0}]}],\"total_vertex_count\":0,\"total_edge_count\":0}");
}

TEST_F(PropertyGraphLogicalDeleteTest, DegreeMomentsShareProducerAndMetadataAndRefreshAfterDelete) {
  const std::vector<std::tuple<DataType, std::string, Property>> props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0)}};
  ASSERT_TRUE(graph_.CreateVertexType("G", props, {"id"}).ok());
  ASSERT_TRUE(graph_.CreateVertexType("Y", props, {"id"}).ok());
  for (const auto* name : {"A", "B", "Empty"})
    ASSERT_TRUE(graph_.CreateEdgeType("G", "Y", name, {}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("G", "Y", "Multi", {}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("Y", "G", "Multi", {}).ok());
  const auto g = graph_.schema().get_vertex_label_id("G");
  const auto y = graph_.schema().get_vertex_label_id("Y");
  for (const auto label : {g, y})
    for (int64_t id = 0; id < 4; ++id) {
      vid_t lid;
      ASSERT_TRUE(graph_.AddVertex(label, Property::from_int64(id), {}, lid, 0).ok());
      ASSERT_EQ(lid, id);
    }
  Allocator allocator(MemoryStrategy::kMemoryOnly, "");
  const auto a = graph_.schema().get_edge_label_id("A");
  const auto b = graph_.schema().get_edge_label_id("B");
  for (const auto& [from, to] : {std::pair{0, 0}, {0, 1}, {1, 1}})
    graph_.AddEdge(g, from, y, to, a, {}, 0, allocator);
  for (const auto& [from, to] : {std::pair{1, 0}, {1, 1}, {1, 2}, {2, 3}})
    graph_.AddEdge(g, from, y, to, b, {}, 0, allocator);
  main::MetadataManager metadata;
  metadata.updateSchema(graph_.schema().to_yaml().value());
  metadata.updateStats(graph_.get_statistics_json());
  const auto* tx = &Constants::DEFAULT_TRANSACTION;
  const auto nodeID = metadata.getCatalog()->getTableCatalogEntry(tx, "G")->getTableID();
  const auto key = [&](const std::string& name) {
    const auto tableName = name == "Multi"
        ? catalog::RelGroupCatalogEntry::getChildTableName(name, "G", "Y") : name;
    const auto relID = metadata.getCatalog()->getTableCatalogEntry(tx, tableName)->getTableID();
    return storage::EndpointDegreeKey{relID, nodeID, common::RelDataDirection::FWD};
  };
  auto stats = metadata.getStatsManager();
  auto multi = stats->getEndpointDegreeStatistics(key("Multi"));
  ASSERT_TRUE(multi); EXPECT_EQ(multi->edge_count, 0u);
  const auto aKey = key("A"), bKey = key("B"), emptyKey = key("Empty");
  auto da = stats->getEndpointDegreeStatistics(aKey);
  ASSERT_TRUE(da); EXPECT_EQ(da->vertex_count, 4u); EXPECT_EQ(da->edge_count, 3u);
  EXPECT_EQ(da->nonzero_vertex_count, 2u);
  ASSERT_TRUE(da->distinct_endpoint_pair_count);
  EXPECT_EQ(*da->distinct_endpoint_pair_count, 3u);
  auto ab = stats->getEndpointPairStatistics(aKey, bKey);
  ASSERT_TRUE(ab); EXPECT_EQ(ab->degree_product_sum, 3u);
  EXPECT_EQ(ab->present_first_degree_second_sum, 3u); EXPECT_EQ(ab->positive_both_count, 1u);
  auto ba = stats->getEndpointPairStatistics(bKey, aKey);
  ASSERT_TRUE(ba); EXPECT_EQ(ba->degree_product_sum, 3u);
  EXPECT_EQ(ba->present_first_degree_second_sum, 1u);
  auto aa = stats->getEndpointPairStatistics(aKey, aKey);
  ASSERT_TRUE(aa); EXPECT_EQ(aa->degree_product_sum, 5u);
  const auto empty = stats->getEndpointDegreeStatistics(emptyKey);
  ASSERT_TRUE(empty); EXPECT_EQ(empty->edge_count, 0u); EXPECT_EQ(empty->nonzero_vertex_count, 0u);
  ASSERT_TRUE(empty->distinct_endpoint_pair_count);
  EXPECT_EQ(*empty->distinct_endpoint_pair_count, 0u);
  auto wrongDirection = aKey; wrongDirection.direction = common::RelDataDirection::BWD;
  EXPECT_FALSE(stats->getEndpointDegreeStatistics(wrongDirection));
  ASSERT_TRUE(graph_.BatchDeleteVertices(g, {1}).ok());
  metadata.updateStats(graph_.get_statistics_json());
  stats = metadata.getStatsManager();
  da = stats->getEndpointDegreeStatistics(aKey);
  ASSERT_TRUE(da); EXPECT_EQ(da->vertex_count, 3u); EXPECT_EQ(da->edge_count, 2u);
  ASSERT_TRUE(da->distinct_endpoint_pair_count);
  EXPECT_EQ(*da->distinct_endpoint_pair_count, 2u);
  ab = stats->getEndpointPairStatistics(aKey, bKey);
  ASSERT_TRUE(ab); EXPECT_EQ(ab->degree_product_sum, 0u);
  EXPECT_EQ(ab->positive_both_count, 0u);
  // Legacy input must clear observations, never retain a stale degree synopsis.
  rapidjson::Document legacy;
  legacy.Parse(graph_.get_statistics_json().c_str());
  legacy.RemoveMember("degree_statistics");
  rapidjson::StringBuffer buffer;
  rapidjson::Writer<rapidjson::StringBuffer> writer(buffer); legacy.Accept(writer);
  metadata.updateStats(std::string(buffer.GetString()));
  EXPECT_FALSE(metadata.getStatsManager()->getEndpointDegreeStatistics(aKey));
}

TEST_F(PropertyGraphLogicalDeleteTest, DegreeCollectionLimitsAreMissingObservationsNotZero) {
  const std::vector<std::tuple<DataType, std::string, Property>> props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0)}};
  ASSERT_TRUE(graph_.CreateVertexType("V", props, {"id"}).ok());
  for (int i = 0; i < 16; ++i)
    ASSERT_TRUE(graph_.CreateEdgeType("V", "V", "R" + std::to_string(i), {}).ok());
  rapidjson::Document before;
  before.Parse(graph_.get_statistics_json().c_str());
  for (int i = 16; i < 18; ++i)
    ASSERT_TRUE(graph_.CreateEdgeType("V", "V", "R" + std::to_string(i), {}).ok());
  rapidjson::Document json;
  json.Parse(graph_.get_statistics_json().c_str());
  const auto& stats = json["degree_statistics"];
  EXPECT_FALSE(stats["complete"].GetBool());
  EXPECT_EQ(stats["endpoints"].Size(), 32u);
  EXPECT_TRUE(stats["endpoints"] == before["degree_statistics"]["endpoints"]);
  EXPECT_TRUE(stats["pairs"] == before["degree_statistics"]["pairs"]);
  for (const auto& endpoint : stats["endpoints"].GetArray()) {
    EXPECT_EQ(endpoint["edge_count"].GetUint64(), 0u);
    EXPECT_EQ(endpoint["nonzero_vertex_count"].GetUint64(), 0u);
  }
  const auto unlimited = std::numeric_limits<uint64_t>::max();
  rapidjson::Document explicitBudgets;
  explicitBudgets.Parse(graph_.get_statistics_json(
      DegreeStatisticsLimits{unlimited, unlimited, unlimited}).c_str());
  EXPECT_FALSE(explicitBudgets["degree_statistics"]["complete"].GetBool());
  EXPECT_TRUE(explicitBudgets["degree_statistics"]["endpoints"] == stats["endpoints"]);
  EXPECT_TRUE(explicitBudgets["degree_statistics"]["pairs"] == stats["pairs"]);
}

TEST_F(PropertyGraphLogicalDeleteTest, ExplicitDegreeBudgetsExactThresholdAndDefaultEquivalence) {
  PrepareDegreeBudgetGraph();
  const auto original = graph_.get_statistics_json();
  EXPECT_EQ(original, graph_.get_statistics_json(DegreeStatisticsLimits{}));
  rapidjson::Document full, defaults;
  full.Parse(graph_.get_statistics_json(DegreeStatisticsLimits{12, 14, 18}).c_str());
  defaults.Parse(original.c_str());
  const auto& degrees = full["degree_statistics"];
  EXPECT_TRUE(degrees["complete"].GetBool());
  EXPECT_TRUE(degrees["distinct_pair_count_complete"].GetBool());
  EXPECT_EQ(degrees["degree_vertex_slots"].GetUint64(), 12u);
  EXPECT_EQ(degrees["degree_edge_visits"].GetUint64(), 14u);
  EXPECT_EQ(degrees["pair_vertex_visits"].GetUint64(), 18u);
  EXPECT_EQ(degrees["endpoints"].Size(), 4u);
  EXPECT_EQ(degrees["pairs"].Size(), 8u);
  EXPECT_TRUE(degrees["endpoints"] == defaults["degree_statistics"]["endpoints"]);
  EXPECT_TRUE(degrees["pairs"] == defaults["degree_statistics"]["pairs"]);
  EXPECT_EQ(degrees["collection_budget"]["vertex_slots"].GetUint64(), 12u);
  EXPECT_EQ(degrees["collection_budget"]["edge_visits"].GetUint64(), 14u);
  EXPECT_EQ(degrees["collection_budget"]["pair_vertex_visits"].GetUint64(), 18u);
  EXPECT_EQ(degrees["maximum_endpoints_per_vertex_type"].GetUint64(), 32u);
  EXPECT_EQ(degrees["maximum_distinct_neighbors_per_owner"].GetUint64(), 65536u);
  // Independent counts for the parallel-edge fixture, not just two API outputs.
  for (const auto& pair : degrees["pairs"].GetArray()) {
    const auto first = std::string(pair["first"]["relationship"].GetString());
    const auto second = std::string(pair["second"]["relationship"].GetString());
    const bool outgoing = std::string(pair["first"]["direction"].GetString()) == "OUT";
    const uint64_t expected = first == second
        ? (first == "R" ? (outgoing ? 10u : 8u) : (outgoing ? 3u : 5u))
        : (outgoing ? 4u : 6u);
    EXPECT_EQ(pair["degree_product_sum"].GetUint64(), expected);
  }
}

TEST_F(PropertyGraphLogicalDeleteTest, ExplicitDegreeBudgetsEachOneBelowRequiredLeavesUnknown) {
  PrepareDegreeBudgetGraph();
  rapidjson::Document full;
  full.Parse(graph_.get_statistics_json(DegreeStatisticsLimits{12, 14, 18}).c_str());
  for (const auto limits : {DegreeStatisticsLimits{11, 14, 18},
                           DegreeStatisticsLimits{12, 13, 18},
                           DegreeStatisticsLimits{12, 14, 17}}) {
    rapidjson::Document partial;
    partial.Parse(graph_.get_statistics_json(limits).c_str());
    const auto& degrees = partial["degree_statistics"];
    EXPECT_FALSE(degrees["complete"].GetBool());
    EXPECT_TRUE(partial["vertex_type_statistics"] == full["vertex_type_statistics"]);
    EXPECT_TRUE(partial["edge_type_statistics"] == full["edge_type_statistics"]);
    EXPECT_LE(degrees["degree_vertex_slots"].GetUint64(), limits.vertex_slots);
    EXPECT_LE(degrees["degree_edge_visits"].GetUint64(), limits.edge_visits);
    EXPECT_LE(degrees["pair_vertex_visits"].GetUint64(), limits.pair_vertex_visits);
    if (limits.pair_vertex_visits == 17) {
      EXPECT_EQ(degrees["endpoints"].Size(), 4u);
      EXPECT_EQ(degrees["pairs"].Size(), 7u);
    } else {
      EXPECT_EQ(degrees["endpoints"].Size(), 3u);
      EXPECT_EQ(degrees["pairs"].Size(), 5u);
    }
    for (const auto& endpoint : degrees["endpoints"].GetArray())
      EXPECT_GT(endpoint["edge_count"].GetUint64(), 0u);
    for (const auto& pair : degrees["pairs"].GetArray())
      EXPECT_GT(pair["degree_product_sum"].GetUint64(), 0u);
  }
}

TEST_F(PropertyGraphLogicalDeleteTest, ExplicitDegreeBudgetsZeroDoesNotBecomeUnbounded) {
  PrepareDegreeBudgetGraph();
  for (const auto limits : {DegreeStatisticsLimits{0, 14, 18},
                           DegreeStatisticsLimits{12, 0, 18},
                           DegreeStatisticsLimits{12, 14, 0}}) {
    rapidjson::Document partial;
    partial.Parse(graph_.get_statistics_json(limits).c_str());
    const auto& degrees = partial["degree_statistics"];
    EXPECT_FALSE(degrees["complete"].GetBool());
    EXPECT_EQ(degrees["pairs"].Size(), 0u);
    if (limits.pair_vertex_visits == 0) {
      EXPECT_EQ(degrees["endpoints"].Size(), 4u);
      EXPECT_EQ(degrees["pair_vertex_visits"].GetUint64(), 0u);
    } else {
      EXPECT_EQ(degrees["endpoints"].Size(), 0u);
      EXPECT_EQ(degrees["degree_vertex_slots"].GetUint64(), 0u);
      EXPECT_EQ(degrees["degree_edge_visits"].GetUint64(), 0u);
    }
  }
}

TEST_F(PropertyGraphLogicalDeleteTest, ExplicitDegreeBudgetsChargeAllocatedSlotsAfterVertexDeletion) {
  PrepareDegreeBudgetGraph();
  const auto g = graph_.schema().get_vertex_label_id("G");
  ASSERT_TRUE(graph_.BatchDeleteVertices(g, {2}).ok());
  EXPECT_EQ(graph_.VertexNum(g, MAX_TIMESTAMP), 2u);
  EXPECT_EQ(graph_.LidNum(g), 3u);
  rapidjson::Document full, insufficient;
  full.Parse(graph_.get_statistics_json(DegreeStatisticsLimits{12, 14, 18}).c_str());
  insufficient.Parse(graph_.get_statistics_json(DegreeStatisticsLimits{10, 14, 18}).c_str());
  EXPECT_TRUE(full["degree_statistics"]["complete"].GetBool());
  EXPECT_EQ(full["degree_statistics"]["degree_vertex_slots"].GetUint64(), 12u);
  EXPECT_EQ(full["degree_statistics"]["pair_vertex_visits"].GetUint64(), 18u);
  EXPECT_FALSE(insufficient["degree_statistics"]["complete"].GetBool());
  EXPECT_EQ(insufficient["degree_statistics"]["endpoints"].Size(), 3u);
  uint64_t livePopulationSlots = 0;
  for (const auto& endpoint : full["degree_statistics"]["endpoints"].GetArray())
    livePopulationSlots += endpoint["vertex_count"].GetUint64();
  EXPECT_EQ(livePopulationSlots, 10u);
}

TEST_F(PropertyGraphLogicalDeleteTest, DistinctEndpointPairsHandleUnsortedParallelAndTypedEdges) {
  const std::vector<std::tuple<DataType, std::string, Property>> props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0)}};
  for (const auto* name : {"G", "Y"})
    ASSERT_TRUE(graph_.CreateVertexType(name, props, {"id"}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("G", "Y", "R", {}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("Y", "G", "R", {}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("G", "G", "Self", {}).ok());
  const auto g = graph_.schema().get_vertex_label_id("G");
  const auto y = graph_.schema().get_vertex_label_id("Y");
  for (const auto label : {g, y})
    for (int64_t id = 0; id < 4; ++id) {
      vid_t lid;
      ASSERT_TRUE(graph_.AddVertex(label, Property::from_int64(id), {}, lid, 0).ok());
    }
  Allocator allocator(MemoryStrategy::kMemoryOnly, "");
  const auto r = graph_.schema().get_edge_label_id("R");
  const auto self = graph_.schema().get_edge_label_id("Self");
  // Duplicates are deliberately separated in mutable insertion order.
  for (const auto& [from, to] : {std::pair{0, 2}, {0, 0}, {0, 2}, {1, 0}, {0, 1}, {1, 0}})
    graph_.AddEdge(g, from, y, to, r, {}, 0, allocator);
  for (const auto& [from, to] : {std::pair{0, 0}, {0, 1}})
    graph_.AddEdge(y, from, g, to, r, {}, 0, allocator);
  // Reciprocal ordered pairs and a self-loop are three distinct pairs.
  for (const auto& [from, to] : {std::pair{0, 1}, {1, 0}, {0, 0}})
    graph_.AddEdge(g, from, g, to, self, {}, 0, allocator);
  main::MetadataManager metadata;
  metadata.updateSchema(graph_.schema().to_yaml().value());
  metadata.updateStats(graph_.get_statistics_json());
  const auto* tx = &Constants::DEFAULT_TRANSACTION;
  const auto key = [&](const std::string& rel, const std::string& src,
                       const std::string& dst, common::RelDataDirection direction) {
    const auto tableName = rel == "R"
        ? catalog::RelGroupCatalogEntry::getChildTableName(rel, src, dst) : rel;
    return storage::EndpointDegreeKey{
        metadata.getCatalog()->getTableCatalogEntry(tx, tableName)->getTableID(),
        metadata.getCatalog()->getTableCatalogEntry(tx,
            direction == common::RelDataDirection::FWD ? src : dst)->getTableID(), direction};
  };
  const auto out = key("R", "G", "Y", common::RelDataDirection::FWD);
  const auto in = key("R", "G", "Y", common::RelDataDirection::BWD);
  for (const auto direction : {common::RelDataDirection::FWD, common::RelDataDirection::BWD}) {
    const auto forward = metadata.getStatsManager()->getEndpointDegreeStatistics(key("R", "G", "Y", direction));
    ASSERT_TRUE(forward); EXPECT_EQ(forward->edge_count, 6u);
    ASSERT_TRUE(forward->distinct_endpoint_pair_count);
    EXPECT_EQ(*forward->distinct_endpoint_pair_count, 4u);
    const auto reverse = metadata.getStatsManager()->getEndpointDegreeStatistics(key("R", "Y", "G", direction));
    ASSERT_TRUE(reverse); EXPECT_EQ(reverse->edge_count, 2u);
    ASSERT_TRUE(reverse->distinct_endpoint_pair_count);
    EXPECT_EQ(*reverse->distinct_endpoint_pair_count, 2u);
    const auto same = metadata.getStatsManager()->getEndpointDegreeStatistics(key("Self", "G", "G", direction));
    ASSERT_TRUE(same); EXPECT_EQ(same->edge_count, 3u);
    ASSERT_TRUE(same->distinct_endpoint_pair_count);
    EXPECT_EQ(*same->distinct_endpoint_pair_count, 3u);
  }
  auto update = [&](const rapidjson::Document& document) {
    rapidjson::StringBuffer buffer;
    rapidjson::Writer<rapidjson::StringBuffer> writer(buffer); document.Accept(writer);
    metadata.updateStats(std::string(buffer.GetString()));
  };
  rapidjson::Document malformed;
  malformed.Parse(graph_.get_statistics_json().c_str());
  for (auto& endpoint : malformed["degree_statistics"]["endpoints"].GetArray())
    if (std::string(endpoint["relationship"].GetString()) == "R" &&
        std::string(endpoint["source_vertex"].GetString()) == "G" &&
        std::string(endpoint["direction"].GetString()) == "OUT")
      endpoint["distinct_endpoint_pair_count"].SetUint64(3);
  update(malformed);
  // A plausible but contradictory OUT/IN observation cannot prove uniqueness.
  for (const auto& endpoint : {out, in}) {
    auto observed = metadata.getStatsManager()->getEndpointDegreeStatistics(endpoint);
    ASSERT_TRUE(observed); EXPECT_FALSE(observed->distinct_endpoint_pair_count);
  }
  for (auto& endpoint : malformed["degree_statistics"]["endpoints"].GetArray())
    endpoint["distinct_endpoint_pair_count"].SetInt(-1);
  update(malformed);
  EXPECT_FALSE(metadata.getStatsManager()->getEndpointDegreeStatistics(out)->distinct_endpoint_pair_count);
  for (auto& endpoint : malformed["degree_statistics"]["endpoints"].GetArray())
    endpoint.RemoveMember("distinct_endpoint_pair_count");
  update(malformed);
  auto legacy = metadata.getStatsManager()->getEndpointDegreeStatistics(out);
  ASSERT_TRUE(legacy); EXPECT_EQ(legacy->edge_count, 6u);
  EXPECT_FALSE(legacy->distinct_endpoint_pair_count);
  ASSERT_TRUE(graph_.BatchDeleteVertices(y, {0}).ok());
  metadata.updateStats(graph_.get_statistics_json());
  for (const auto& endpoint : {out, in}) {
    auto observed = metadata.getStatsManager()->getEndpointDegreeStatistics(endpoint);
    ASSERT_TRUE(observed); EXPECT_EQ(observed->edge_count, 3u);
    ASSERT_TRUE(observed->distinct_endpoint_pair_count);
    EXPECT_EQ(*observed->distinct_endpoint_pair_count, 2u);
  }
}

TEST_F(PropertyGraphLogicalDeleteTest, DistinctEndpointPairBudgetLeavesDegreeEvidenceKnown) {
  const std::vector<std::tuple<DataType, std::string, Property>> props = {
      {DataTypeId::kInt64, "id", Property::from_int64(0)}};
  ASSERT_TRUE(graph_.CreateVertexType("Owner", props, {"id"}).ok());
  ASSERT_TRUE(graph_.CreateVertexType("Neighbor", props, {"id"}).ok());
  ASSERT_TRUE(graph_.CreateEdgeType("Owner", "Neighbor", "R", {}).ok());
  const auto owner = graph_.schema().get_vertex_label_id("Owner");
  const auto neighbor = graph_.schema().get_vertex_label_id("Neighbor");
  const auto rel = graph_.schema().get_edge_label_id("R");
  constexpr uint64_t count = 65'537;
  ASSERT_TRUE(graph_.EnsureCapacity(neighbor, count).ok());
  vid_t lid;
  ASSERT_TRUE(graph_.AddVertex(owner, Property::from_int64(0), {}, lid, 0).ok());
  for (uint64_t id = 0; id < count; ++id)
    ASSERT_TRUE(graph_.AddVertex(neighbor, Property::from_int64(id), {}, lid, 0).ok());
  ASSERT_TRUE(graph_.EnsureCapacity(owner, neighbor, rel, count).ok());
  Allocator allocator(MemoryStrategy::kMemoryOnly, "");
  for (uint64_t id = 0; id < count; ++id)
    graph_.AddEdge(owner, 0, neighbor, id, rel, {}, 0, allocator);
  rapidjson::Document document;
  document.Parse(graph_.get_statistics_json().c_str());
  const auto& stats = document["degree_statistics"];
  EXPECT_TRUE(stats["complete"].GetBool());
  EXPECT_FALSE(stats["distinct_pair_count_complete"].GetBool());
  ASSERT_EQ(stats["endpoints"].Size(), 2u);
  for (const auto& endpoint : stats["endpoints"].GetArray()) {
    EXPECT_EQ(endpoint["edge_count"].GetUint64(), count);
    if (std::string(endpoint["direction"].GetString()) == "OUT") {
      EXPECT_FALSE(endpoint.HasMember("distinct_endpoint_pair_count"));
    } else {
      ASSERT_TRUE(endpoint.HasMember("distinct_endpoint_pair_count"));
      EXPECT_EQ(endpoint["distinct_endpoint_pair_count"].GetUint64(), count);
    }
  }
  const auto unlimited = std::numeric_limits<uint64_t>::max();
  rapidjson::Document explicitBudgets;
  explicitBudgets.Parse(graph_.get_statistics_json(
      DegreeStatisticsLimits{unlimited, unlimited, unlimited}).c_str());
  EXPECT_TRUE(explicitBudgets["degree_statistics"]["complete"].GetBool());
  EXPECT_FALSE(explicitBudgets["degree_statistics"]["distinct_pair_count_complete"].GetBool());
  EXPECT_TRUE(explicitBudgets["degree_statistics"]["endpoints"] == stats["endpoints"]);
  EXPECT_TRUE(explicitBudgets["degree_statistics"]["pairs"] == stats["pairs"]);
}
}  // namespace neug
