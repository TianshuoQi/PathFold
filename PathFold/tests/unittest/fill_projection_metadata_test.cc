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
// Registration against compiler metadata only. FILL and queries are never
// executed and no graph storage or persistent catalog is opened.
#include <gtest/gtest.h>

#include <algorithm>
#include <cstring>
#include <limits>
#include <set>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/bound_scan_source.h"
#include "neug/compiler/binder/copy/bound_copy_from.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/common/serializer/buffered_reader.h"
#include "neug/compiler/common/serializer/buffered_serializer.h"
#include "neug/compiler/common/serializer/serializer.h"
#include "neug/compiler/gopt/g_alias_manager.h"
#include "neug/compiler/gopt/g_physical_convertor.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/parser.h"
#include "neug/execution/execute/ops/retrieve/variadic_rel_build.h"
#include "neug/storages/graph/schema.h"

#include "neug/utils/exception/exception.h"

namespace neug::binder {
namespace {

TEST(FillMetadataSerialization, ReadsBothLegacyBranchesAndMergedReadiness) {
  using catalog::FillAggregateNumericContract;
  using catalog::FillIndexAuxInfo;
  const std::string source = "legacy-layout-fixture-source";
  FillIndexAuxInfo info(catalog::FillEntryType::NODE, "A", "n", "n",
                        {"present"}, {}, common::PatternIR{}, source);
  info.setAggregateNumericContract(FillAggregateNumericContract::SIGNED_INTEGER_WRAP);
  info.setPresenceColumns({"present"});
  info.setWorkloadCompatibility(true);
  info.setRewriteReady(false);
  auto encoded = info.serialize();
  std::vector<uint8_t> original(encoded->getBlobData(),
                                 encoded->getBlobData() + encoded->getSize());
  const auto sourceStart = std::search(original.begin(), original.end(),
                                      source.begin(), source.end());
  ASSERT_NE(sourceStart, original.end());
  // The original query is the first length-prefixed field of the versioned
  // block. Reuse the legacy fixed prefix and supply historical wire layouts.
  const auto blockHeader = static_cast<size_t>(sourceStart - original.begin()) -
                           sizeof(uint64_t) * 2 - sizeof(uint32_t);
  for (const auto layout : {5, 6, 60, 7, 8}) {
    SCOPED_TRACE(layout);
    auto block = std::make_shared<common::BufferedSerializer>();
    common::Serializer writer(block);
    writer.serializeValue(source);
    writer.serializeVector(std::vector<catalog::FillPatternElementOrigin>{});
    writer.serializeVector(std::vector<catalog::FillPatternElementOrigin>{});
    writer.serializeValue(std::string{});
    writer.serializeValue(std::string{});
    writer.serializeValue(static_cast<uint8_t>(info.getAggregateNumericContract()));
    writer.serializeValue(static_cast<uint8_t>(info.getAggregateForm()));
    if (layout == 60) writer.serializeValue(false);  // upstream v6 snapshot flag
    writer.serializeVector(std::vector<std::string>{});
    if (layout != 60) writer.serializeValue(true);  // workload compatibility
    if (layout >= 7) writer.serializeValue(false);  // persisted readiness
    if (layout == 6 || layout == 8) {
      writer.serializeVector(std::vector<catalog::FillExistsPredicate>{});
      writer.serializeVector(std::vector<std::string>{"present"});
    }
    auto fixture = std::make_shared<common::BufferedSerializer>();
    fixture->write(original.data(), blockHeader);
    fixture->write(static_cast<uint32_t>(layout == 60 ? 6 : layout));
    fixture->write(block->getSize());
    fixture->write(block->getBlobData(), block->getSize());
    std::unique_ptr<FillIndexAuxInfo> restored(FillIndexAuxInfo::deserialize(
        std::make_unique<common::BufferReader>(fixture->getBlobData(), fixture->getSize())));
    EXPECT_EQ(restored->getSourceQuery(), source);
    EXPECT_EQ(restored->isRewriteReady(), layout == 5 || layout == 6);
    EXPECT_EQ(restored->getPresenceColumns(),
              (layout == 6 || layout == 8) ? std::vector<std::string>{"present"}
                                           : std::vector<std::string>{});
    auto migrated = restored->serialize();
    std::unique_ptr<FillIndexAuxInfo> reopened(FillIndexAuxInfo::deserialize(
        std::make_unique<common::BufferReader>(migrated->getBlobData(), migrated->getSize())));
    EXPECT_EQ(reopened->isRewriteReady(), restored->isRewriteReady());
    EXPECT_EQ(reopened->getPresenceColumns(), restored->getPresenceColumns());
  }
}

class FillProjectionMetadata : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: Comment
      type_id: 0
      properties:
        - property_id: 0
          property_name: CommentId
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: iv_count
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 2
          property_name: iv_present
          property_type:
            primitive_type: DT_BOOL
      primary_keys: [CommentId]
    - type_name: Post
      type_id: 1
      properties:
        - property_id: 0
          property_name: PostId
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: iv_count
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [PostId]
    - type_name: Tag
      type_id: 2
      properties:
        - property_id: 0
          property_name: TagId
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [TagId]
  edge_types:
    - type_name: CommentTag
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: Comment, destination_vertex: Tag, relation: MANY_TO_MANY}
      properties: []
    - type_name: PostTag
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: Post, destination_vertex: Tag, relation: MANY_TO_MANY}
      properties: []
    - type_name: ReplyComment
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: Comment, destination_vertex: Comment, relation: MANY_TO_MANY}
      properties: []
    - type_name: ReplyPost
      type_id: 3
      vertex_type_pair_relations:
        - {source_vertex: Comment, destination_vertex: Post, relation: MANY_TO_MANY}
      properties: []
    - type_name: CommentTagCount
      type_id: 4
      vertex_type_pair_relations:
        - {source_vertex: Comment, destination_vertex: Tag, relation: MANY_TO_MANY}
      properties:
        - property_id: 0
          property_name: iv_count
          property_type:
            primitive_type: DT_SIGNED_INT64
    - type_name: PostCommentClosure
      type_id: 5
      vertex_type_pair_relations:
        - {source_vertex: Post, destination_vertex: Comment, relation: MANY_TO_MANY}
      properties: []
    - type_name: PostPostClosure
      type_id: 6
      vertex_type_pair_relations:
        - {source_vertex: Post, destination_vertex: Post, relation: MANY_TO_MANY}
      properties: []
    - type_name: CommentTagFunctional
      type_id: 7
      vertex_type_pair_relations:
        - {source_vertex: Comment, destination_vertex: Tag, relation: MANY_TO_ONE}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }

  void expectCanonical(const std::string& target, const std::string& source,
                       size_t existsPredicates = 0) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    std::unique_ptr<BoundStatement> statement;
    ASSERT_NO_THROW(statement = binder.bind(*parsed[0]));
    const auto* copy = statement->constCast<BoundCopyFrom>().getInfo();
    const auto& regular = copy->source->constCast<BoundQueryScanSource>()
                              .statement->constCast<BoundRegularQuery>();
    ASSERT_EQ(regular.getNumSingleQueries(), 1u);
    ASSERT_EQ(regular.getSingleQuery(0)->getNumQueryParts(), 1u);
    EXPECT_FALSE(regular.getSingleQuery(0)->getQueryPart(0)
                     ->hasProjectionBodyPredicate());
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_FALSE(info.usesWorkloadCompatibility());
    EXPECT_EQ(info.getAggregateForm(), catalog::FillAggregateForm::CANONICAL_BASE);
    EXPECT_EQ(info.getAggregateNumericContract(),
              catalog::FillAggregateNumericContract::SIGNED_INTEGER_WRAP);
    EXPECT_EQ(info.getExistsPredicates().size(), existsPredicates);
    EXPECT_NE(info.getSourceQuery().find("WITH"), std::string::npos);
    EXPECT_NE(info.getSourceQuery().find("RETURN"), std::string::npos);
    EXPECT_GE(info.getTargetColumns().size(), 2u);  // User count + row count.
    const auto& pattern = info.getPatternIR();
    for (const auto& node : pattern.nodesInfo) {
      if (node.varName == "m") {
        EXPECT_EQ(node.nodeLabels.size(), 1u);
      }
    }
  }

  void expectRejected(const std::string& source) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL Comment(iv_count) FROM (" + source + ")");
    Binder binder(context.get());
    EXPECT_ANY_THROW(binder.bind(*parsed[0]));
    EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction()).empty());
  }

  void expectCountPipeline(const std::string& target, const std::string& source,
                           size_t existsPredicates, bool presence) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    std::unique_ptr<BoundStatement> statement;
    ASSERT_NO_THROW(statement = binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_FALSE(info.usesWorkloadCompatibility());
    EXPECT_EQ(info.getAggregateForm(), catalog::FillAggregateForm::CANONICAL_BASE);
    EXPECT_EQ(info.getExistsPredicates().size(), existsPredicates);
    EXPECT_EQ(info.getPresenceColumns().size(), presence ? 1u : 0u);
    EXPECT_EQ(info.getTargetColumns().size(), presence ? 3u : 2u);
    EXPECT_NE(info.getSourceQuery().find("WITH"), std::string::npos);
    const auto& regular = statement->constCast<BoundCopyFrom>().getInfo()
                              ->source->constCast<BoundQueryScanSource>()
                              .statement->constCast<BoundRegularQuery>();
    const auto* query = regular.getSingleQuery(0);
    // The materialization keeps its original stages; only the maintenance
    // definition is proven to be a COUNT over the union of mandatory graphs.
    EXPECT_GE(query->getNumQueryParts(), 2u);
    EXPECT_FALSE(query->getQueryPart(query->getNumQueryParts() - 1)
                     ->getProjectionBody()->hasAggregateExpressions());
  }

  // A staged COUNT/SUM pipeline (an aggregate feeding a later MATCH) keeps its
  // stages and is maintained from them (anchored plan) with a private source
  // row count. It is not flattened into one canonical aggregate and has no
  // user presence column, so it is never advertised as a row count.
  void expectStagedCountPipeline(const std::string& target, const std::string& source,
                                 size_t existsPredicates, size_t userColumns) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_FALSE(info.usesWorkloadCompatibility());
    EXPECT_EQ(info.getAggregateForm(), catalog::FillAggregateForm::LEGACY_COMPUTED);
    EXPECT_EQ(info.getExistsPredicates().size(), existsPredicates);
    EXPECT_TRUE(info.getPresenceColumns().empty());
    EXPECT_EQ(info.getTargetColumns().size(), userColumns + 1);  // + row count
    EXPECT_NE(info.getSourceQuery().find("WITH"), std::string::npos);
  }

  void expectReverseClosure(const std::string& target, const std::string& label) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + "() FROM ("
        "MATCH (m:Comment:Post)-[:ReplyComment|ReplyPost*0..]->(p:Post) "
        "WITH DISTINCT p AS src, m AS dst "
        "WHERE label(src) = 'Post' AND label(dst) = '" + label + "' "
        "RETURN src, dst)");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_TRUE(info.usesWorkloadCompatibility());
    const auto& pattern = info.getPatternIR();
    const auto src = pattern.nodeUniqNameToPos.find(info.getSrcNodeUniqueName());
    const auto dst = pattern.nodeUniqNameToPos.find(info.getDstNodeUniqueName());
    ASSERT_NE(src, pattern.nodeUniqNameToPos.end());
    ASSERT_NE(dst, pattern.nodeUniqNameToPos.end());
    EXPECT_EQ(pattern.nodesInfo[src->second].varName, "p");
    EXPECT_EQ(pattern.nodesInfo[dst->second].varName, "m");
    ASSERT_EQ(pattern.relsInfo.size(), 1u);
    EXPECT_EQ(pattern.relsInfo[0].srcNodeIdx, dst->second);
    EXPECT_EQ(pattern.relsInfo[0].dstNodeIdx, src->second);
    EXPECT_EQ(info.getRecursiveRelLowerBound(), 0u);
  }

  void expectProjectionPresence(const std::string& target,
                                const std::string& source,
                                bool hasValue) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_TRUE(info.usesWorkloadCompatibility());
    EXPECT_EQ(info.getPresenceColumns(),
              (std::vector<std::string>{"iv_present"}));
    ASSERT_EQ(info.getIndexColumnInfos().size(), hasValue ? 1u : 0u);
    EXPECT_EQ(info.getTargetColumns(), hasValue
        ? (std::vector<std::string>{"iv_count", "iv_present"})
        : (std::vector<std::string>{"iv_present"}));
    if (hasValue) {
      const auto& value = info.getIndexColumnInfos()[0];
      EXPECT_EQ(value->columnType, catalog::IndexColumnType::NODE_PROPERTY);
      EXPECT_EQ(value->propertyName, "TagId");
    }
    EXPECT_EQ(info.getSourceQuery(), source);
  }

  void expectSumPresenceRecompute(const std::string& source) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL Comment(iv_count, iv_present) FROM (" + source + ")");
    Binder binder(context.get());
    ASSERT_NO_THROW(binder.bind(*parsed[0]));
    const auto entries = context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction());
    ASSERT_EQ(entries.size(), 1u);
    const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
    EXPECT_TRUE(info.requiresSourceRecompute());
    EXPECT_FALSE(info.usesWorkloadCompatibility());
    EXPECT_FALSE(info.getRowCountColumn().empty());
    ASSERT_EQ(info.getTargetColumns().size(), 3u);
    EXPECT_EQ(info.getTargetColumns()[0], "iv_count");
    EXPECT_EQ(info.getTargetColumns()[1], "iv_present");
    EXPECT_EQ(info.getTargetColumns()[2], info.getRowCountColumn());
    EXPECT_EQ(info.getSourceQuery(), source);
  }

  void expectProjectionRejected(const std::string& target,
                                const std::string& source) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + " FROM (" + source + ")");
    Binder binder(context.get());
    EXPECT_ANY_THROW(binder.bind(*parsed[0]));
    EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction()).empty());
  }

  static std::string functionalHint(const std::string& relationships,
                                    const std::string& anchor = "m") {
    return "/*+ NEUG_ASSUME_FUNCTIONAL_V1 {\"anchor\":\"" + anchor +
        "\",\"relationships\":[" + relationships + "]} */ ";
  }

  static std::string outgoing(const std::string& binding,
                              const std::string& types) {
    return "{\"binding\":\"" + binding + "\",\"types\":[" + types +
        "],\"at_most_one_outgoing\":true,\"at_most_one_incoming\":false}";
  }

  const std::string graph =
      "MATCH (m:Comment:Post)-[:CommentTag|PostTag]->(t:Tag) ";
  const std::string existsGraph = graph +
      "MATCH (r:Comment)-[:ReplyComment|ReplyPost]->(m) "
      "WHERE NOT EXISTS { MATCH (r)-[:CommentTag]->(t) } ";
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(FillProjectionMetadata, CommentLabelBranchUsesCanonicalCount) {
  expectCanonical("Comment(iv_count)", graph +
      "WITH m AS key, count(*) AS value WHERE label(key) = 'Comment' "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, PostLabelBranchUsesItsOwnPrimaryKey) {
  expectCanonical("Post(iv_count)", graph +
      "WITH m AS key, count(*) AS value WHERE 'Post' = label(key) "
      "RETURN key.PostId, value");
}

TEST_F(FillProjectionMetadata, DerivedEdgeBranchPreservesBothIdentityKeys) {
  expectCanonical("CommentTagCount()", existsGraph +
      "WITH m AS src, t AS dst, count(*) AS value "
      "WHERE label(src) = 'Comment' AND label(dst) = 'Tag' "
      "RETURN src.CommentId, dst.TagId, value", 1);
}

TEST_F(FillProjectionMetadata, AntiJoinDependencySurvivesNodeLabelDispatch) {
  expectCanonical("Comment(iv_count)", existsGraph +
      "WITH m AS key, count(*) AS value WHERE label(key) = 'Comment' "
      "RETURN key.CommentId, value", 1);
}

TEST_F(FillProjectionMetadata, PureProjectionWrapperUsesCanonicalCount) {
  expectCanonical("Comment(iv_count)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m AS key, count(*) AS value RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, MandatoryNodeCountKeepsCanonicalArgument) {
  expectCanonical("Comment(iv_count)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m AS key, count(t) AS value RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, AggregateResultFilterIsNotPushedBelowGrouping) {
  expectRejected(graph +
      "WITH m AS key, count(*) AS value "
      "WHERE label(key) = 'Comment' AND value > 1 "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, AdditionalGroupingKeyIsNotDropped) {
  expectRejected(graph +
      "WITH m AS key, t, count(*) AS value WHERE label(key) = 'Comment' "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, MultilabelKeyRequiresAnExactLabelBranch) {
  expectRejected(graph +
      "WITH m AS key, count(*) AS value RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, WrongTargetLabelCannotWriteCarrier) {
  expectRejected(graph +
      "WITH m AS key, count(*) AS value WHERE label(key) = 'Post' "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, LabelDisjunctionIsNotAnExactCarrierDomain) {
  expectRejected(graph +
      "WITH m AS key, count(*) AS value "
      "WHERE label(key) = 'Comment' OR label(key) = 'Post' "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, LimitBeforeDispatchCannotBeRemoved) {
  expectRejected(graph +
      "WITH m AS key, count(*) AS value LIMIT 2 "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, UnsupportedExistsDependencyStillRejects) {
  expectRejected(graph +
      "WHERE NOT EXISTS { MATCH (m)-[:CommentTag]->(hidden:Tag) } "
      "WITH m AS key, count(*) AS value WHERE label(key) = 'Comment' "
      "RETURN key.CommentId, value");
}

TEST_F(FillProjectionMetadata, MandatoryNodeCountWrapperPreservesPresence) {
  expectCountPipeline("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m AS key, count(t) AS value "
      "RETURN key.CommentId, value, true", 0, true);
}

TEST_F(FillProjectionMetadata, CountOfMandatoryNodeThenSumHasCanonicalCountState) {
  expectStagedCountPipeline("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m, count(t) AS amount "
      "MATCH (r:Comment)-[:ReplyComment]->(m) "
      "WITH r AS key, sum(amount) AS value "
      "RETURN key.CommentId, value, true", 0, 2);
}

TEST_F(FillProjectionMetadata, DerivedCountPipelineKeepsAntiJoinAndEndpointIdentity) {
  expectStagedCountPipeline("CommentTagCount()",
      "MATCH (a:Comment)-[:ReplyComment]->(b:Comment)-[:ReplyComment]->(m:Comment) "
      "WHERE NOT EXISTS { MATCH (a)-[:ReplyComment]->(m) } "
      "WITH m, count(*) AS paths "
      "MATCH (m)-[:CommentTag]->(t:Tag) "
      "WITH m AS src, t AS dst, sum(paths) AS value "
      "RETURN src.CommentId, dst.TagId, value", 1, 1);
}

TEST_F(FillProjectionMetadata, NullableCountPipelineIsNotAdvertisedAsRowCount) {
  expectStagedCountPipeline("Comment(iv_count)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m, count(CASE WHEN t.TagId > 0 THEN 1 ELSE NULL END) AS amount "
      "MATCH (r:Comment)-[:ReplyComment]->(m) "
      "WITH r AS key, sum(amount) AS value RETURN key.CommentId, value", 0, 1);
}

TEST_F(FillProjectionMetadata, OptionalCountPipelineIsNotFlattened) {
  expectStagedCountPipeline("Comment(iv_count)",
      "MATCH (m:Comment) OPTIONAL MATCH (m)-[:CommentTag]->(t:Tag) "
      "WITH m, count(t) AS amount "
      "MATCH (r:Comment)-[:ReplyComment]->(m) "
      "WITH r AS key, sum(amount) AS value RETURN key.CommentId, value", 0, 1);
}

TEST_F(FillProjectionMetadata, AggregateFilteredCountPipelineIsNotFlattened) {
  expectStagedCountPipeline("Comment(iv_count)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m, count(*) AS amount WHERE amount > 1 "
      "MATCH (r:Comment)-[:ReplyComment]->(m) "
      "WITH r AS key, sum(amount) AS value RETURN key.CommentId, value", 0, 1);
}

TEST_F(FillProjectionMetadata, RecursiveDerivedEdgeUsesReturnOrderAcrossLabels) {
  expectReverseClosure("PostCommentClosure", "Comment");
}

TEST_F(FillProjectionMetadata, RecursiveDerivedEdgeUsesReturnOrderForSameLabel) {
  // A same-label closure keyed by WITH aliases is source-maintained, and the
  // binder requires its keys to be bound by the required MATCH (write it with
  // property keys, as ROOT_POST does). The cross-label form above still takes
  // the workload route.
  const auto parsed = parser::Parser::parseQuery(
      "FILL PostPostClosure() FROM ("
      "MATCH (m:Comment:Post)-[:ReplyComment|ReplyPost*0..]->(p:Post) "
      "WITH DISTINCT p AS src, m AS dst "
      "WHERE label(src) = 'Post' AND label(dst) = 'Post' "
      "RETURN src, dst)");
  Binder binder(context.get());
  try {
    binder.bind(*parsed[0]);
    ADD_FAILURE() << "same-label alias-keyed closure was registered";
  } catch (const exception::BinderException& error) {
    EXPECT_NE(std::string(error.what()).find("Source-maintained FILL keys"), std::string::npos)
        << error.what();
  }
  EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction()).empty());
}

TEST_F(FillProjectionMetadata, RecursiveDerivedEdgeCannotDiscardOutputFilter) {
  const auto parsed = parser::Parser::parseQuery(
      "FILL PostCommentClosure() FROM ("
      "MATCH (m:Comment)-[:ReplyComment|ReplyPost*0..]->(p:Post) "
      "WITH DISTINCT p AS src, m AS dst WHERE dst.CommentId > 1 "
      "RETURN src, dst)");
  Binder binder(context.get());
  EXPECT_ANY_THROW(binder.bind(*parsed[0]));
  EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction()).empty());
}

TEST_F(FillProjectionMetadata, FunctionalProjectionRetainsItsOnlyPresenceColumn) {
  expectProjectionPresence("Comment(iv_present)",
      "MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN m.CommentId, true", false);
}

TEST_F(FillProjectionMetadata, FunctionalDistinctProjectionKeepsValueBeforePresence) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN DISTINCT m.CommentId, t.TagId, true", true);
}

TEST_F(FillProjectionMetadata, SumPresenceKeepsIndependentSourceRowCount) {
  expectSumPresenceRecompute(
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "RETURN m.CommentId, SUM(t.TagId), true");
}

TEST_F(FillProjectionMetadata, SumPresenceAliasesKeepSourceRuntimeContract) {
  expectSumPresenceRecompute(
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "WITH m, SUM(t.TagId) AS amount RETURN m.CommentId, amount, true");
}

TEST_F(FillProjectionMetadata, SumPresenceStillRejectsNullableContributions) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "RETURN m.CommentId, SUM(CASE WHEN t.TagId=1 THEN t.TagId "
      "ELSE CAST(NULL,'INT64') END), true");
}

TEST_F(FillProjectionMetadata, WorkloadPresenceRequiresPhysicalBoolStorage) {
  expectProjectionRejected("Comment(iv_count)",
      "MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN m.CommentId, true");
}

TEST_F(FillProjectionMetadata, WorkloadPresenceRejectsFalseLiteral) {
  expectProjectionRejected("Comment(iv_present)",
      "MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN m.CommentId, false");
}

TEST_F(FillProjectionMetadata, WorkloadPresenceCannotShiftValueColumnPositions) {
  expectProjectionRejected("Comment(iv_present, iv_count)",
      "MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN m.CommentId, true, t.TagId");
}

TEST_F(FillProjectionMetadata, ProjectionPresenceCannotCollapseParallelMatches) {
  expectProjectionRejected("Comment(iv_present)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "RETURN m.CommentId, true");
}

TEST_F(FillProjectionMetadata, DistinctPairDoesNotProveOneDestinationPerAnchor) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[:CommentTag]->(t:Tag) "
      "RETURN DISTINCT m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, OptionalProjectionCannotUseMandatoryPresence) {
  expectProjectionRejected("Comment(iv_present)",
      "OPTIONAL MATCH (m:Comment)-[:CommentTagFunctional]->(t:Tag) "
      "RETURN m.CommentId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalProjectionStoresValueAndPresence) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\"")) +
      "RETURN m.CommentId, t.TagId, true", true);
  // The declaration is scoped to this FILL. It does not mutate the schema.
  const auto* entry = context->getCatalog()->getTableCatalogEntry(
      context->getTransaction(), "CommentTag");
  EXPECT_FALSE(entry->constCast<catalog::RelTableCatalogEntry>()
                   .isSingleMultiplicity(common::RelDataDirection::FWD));
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalProjectionProvesTheCompletePath) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[a:ReplyComment]->(r:Comment)-[b:CommentTag]->(t:Tag) " +
      functionalHint(outgoing("a", "\"ReplyComment\"") + "," +
                     outgoing("b", "\"CommentTag\"")) +
      "RETURN m.CommentId, t.TagId, true", true);
}

TEST_F(FillProjectionMetadata, DeclaredIncomingBoundPropagatesFromTheRealDestination) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)<-[a:ReplyComment]-(r:Comment)-[b:CommentTag]->(t:Tag) " +
      functionalHint(
          "{\"binding\":\"a\",\"types\":[\"ReplyComment\"],"
          "\"at_most_one_outgoing\":false,\"at_most_one_incoming\":true}," +
          outgoing("b", "\"CommentTag\"")) +
      "RETURN m.CommentId, t.TagId, true", true);
}

TEST_F(FillProjectionMetadata, DeclaredJointUnionCanHaveMultipleEffectiveTypes) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag|CommentTagFunctional]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\",\"CommentTagFunctional\"")) +
      "RETURN m.CommentId, t.TagId, true", true);
}

TEST_F(FillProjectionMetadata, DeclaredJointUnionSurvivesEndpointTypePruning) {
  expectProjectionPresence("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag|PostTag]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\",\"PostTag\"")) +
      "RETURN m.CommentId, t.TagId, true", true);
}

TEST_F(FillProjectionMetadata, SeparatePerTypeBoundsDoNotProveTheUnion) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag|CommentTagFunctional]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\"") + "," +
                     outgoing("e", "\"CommentTagFunctional\"")) +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalDirectionMustReachEveryEdge) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
      functionalHint(
          "{\"binding\":\"e\",\"types\":[\"CommentTag\"],"
          "\"at_most_one_outgoing\":false,\"at_most_one_incoming\":true}") +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalPathCannotOmitAnEdge) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[a:ReplyComment]->(r:Comment)-[b:CommentTag]->(t:Tag) " +
      functionalHint(outgoing("a", "\"ReplyComment\"")) +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalPathCannotIgnoreDisconnectedRows) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag), (other:Post) " +
      functionalHint(outgoing("e", "\"CommentTag\"")) +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalTypesAndBindingsMustMatchCatalog) {
  const std::vector<std::string> declarations{
      outgoing("wrong", "\"CommentTag\""),
      outgoing("e", "\"MissingRelationship\""),
      outgoing("e", "\"Comment\""),
      outgoing("e", "\"PostTag\""),
      outgoing("e", "\"CommentTag\",\"MissingRelationship\""),
      outgoing("e", "\"CommentTag\",\"CommentTag\"")};
  for (const auto& declaration : declarations) {
    SCOPED_TRACE(declaration);
    expectProjectionRejected("Comment(iv_count, iv_present)",
        "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
        functionalHint(declaration) + "RETURN m.CommentId, t.TagId, true");
  }
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalUnionMustCoverEveryEffectiveType) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag|CommentTagFunctional]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTagFunctional\"")) +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalAnchorMustBeTheReturnedPrimaryKey) {
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\""), "t") +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalJsonRejectsAmbiguousOrUntypedClaims) {
  const std::vector<std::string> declarations{
      "{\"binding\":\"e\",\"types\":[\"CommentTag\"],\"proof\":true}",
      "{\"binding\":\"e\",\"types\":[\"CommentTag\"],"
      "\"at_most_one_outgoing\":\"true\",\"at_most_one_incoming\":false}",
      "{\"binding\":\"e\",\"types\":[\"CommentTag\"],"
      "\"at_most_one_outgoing\":true,\"at_most_one_outgoing\":false,"
      "\"at_most_one_incoming\":false}",
      "{\"binding\":\"e\",\"types\":[\"CommentTag\"],"
      "\"at_most_one_outgoing\":false,\"at_most_one_incoming\":false}",
      "{\"binding\":\"e\",\"types\":[\"CommentTag\"],"
      "\"at_most_one_outgoing\":true,\"at_most_one_incoming\":false,"
      "\"unique_endpoints\":true}"};
  for (const auto& declaration : declarations) {
    SCOPED_TRACE(declaration);
    expectProjectionRejected("Comment(iv_count, iv_present)",
        "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
        functionalHint(declaration) + "RETURN m.CommentId, t.TagId, true");
  }
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalHintCannotBeRepeated) {
  const auto hint = functionalHint(outgoing("e", "\"CommentTag\""));
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " + hint + hint +
      "RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, AStringLiteralCannotDeclareFunctionalRows) {
  const auto hint = functionalHint(outgoing("e", "\"CommentTag\""));
  expectProjectionRejected("Comment(iv_count, iv_present)",
      "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) WHERE '" + hint +
      "' <> '' RETURN m.CommentId, t.TagId, true");
}

TEST_F(FillProjectionMetadata, DeclaredFunctionalSourcePersistsAndRebindsIndependently) {
  const auto source = "MATCH (m:Comment)-[e:CommentTag]->(t:Tag) " +
      functionalHint(outgoing("e", "\"CommentTag\"")) +
      "RETURN m.CommentId, t.TagId, true";
  expectProjectionPresence("Comment(iv_count, iv_present)", source, true);
  const auto entries = context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction());
  ASSERT_EQ(entries.size(), 1u);
  const auto& info = entries[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
  const auto serialized = info.serialize();
  std::unique_ptr<catalog::FillIndexAuxInfo> restored(
      catalog::FillIndexAuxInfo::deserialize(std::make_unique<common::BufferReader>(
          serialized->getBlobData(), serialized->getSize())));
  ASSERT_NE(restored, nullptr);
  EXPECT_EQ(restored->getSourceQuery(), source);
  auto copied = restored->copy();
  EXPECT_EQ(copied->cast<catalog::FillIndexAuxInfo>().getSourceQuery(), source);
  const auto replay = restored->toCypher(*entries[0], catalog::ToCypherInfo{});
  EXPECT_NE(replay.find(source), std::string::npos);
  context.reset();
  metadata.reset();
  SetUp();
  const auto parsed = parser::Parser::parseQuery(replay);
  Binder binder(context.get());
  ASSERT_NO_THROW(binder.bind(*parsed[0]));
  const auto rebound = context->getCatalog()->getExtendedIndexEntries(
      context->getTransaction());
  ASSERT_EQ(rebound.size(), 1u);
  EXPECT_EQ(rebound[0]->getAuxInfo().cast<catalog::FillIndexAuxInfo>()
                .getSourceQuery(), source);
}

// This fixture deliberately gives both labels the same scalar key type and
// property name. Their id values may overlap: a group FILL must retain the
// node label through DISTINCT and physical child-table routing.
class FillRecursiveGroupMetadata : public ::testing::Test {
 protected:
  void SetUp() override {
    metadata = std::make_unique<main::MetadataManager>();
    metadata->updateSchema(std::string(R"yaml(
schema:
  vertex_types:
    - type_name: COMMENT
      type_id: 0
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: value
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
    - type_name: POST
      type_id: 1
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
        - property_id: 1
          property_name: value
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_name: REPLYOF
      type_id: 0
      vertex_type_pair_relations:
        - {source_vertex: COMMENT, destination_vertex: COMMENT, relation: MANY_TO_MANY}
        - {source_vertex: COMMENT, destination_vertex: POST, relation: MANY_TO_MANY}
      properties: []
    - type_name: ROOT_POST
      type_id: 1
      vertex_type_pair_relations:
        - {source_vertex: COMMENT, destination_vertex: POST, relation: MANY_TO_MANY}
        - {source_vertex: POST, destination_vertex: POST, relation: MANY_TO_MANY}
      properties: []
    - type_name: POST_ROOT
      type_id: 2
      vertex_type_pair_relations:
        - {source_vertex: POST, destination_vertex: COMMENT, relation: MANY_TO_MANY}
        - {source_vertex: POST, destination_vertex: POST, relation: MANY_TO_MANY}
      properties: []
    - type_name: INCOMPLETE_ROOT
      type_id: 3
      vertex_type_pair_relations:
        - {source_vertex: COMMENT, destination_vertex: POST, relation: MANY_TO_MANY}
        - {source_vertex: COMMENT, destination_vertex: COMMENT, relation: MANY_TO_MANY}
      properties: []
)yaml"));
    context = std::make_unique<main::ClientContext>(metadata.get());
  }

  void expectGroup(const std::string& target, const std::string& returns,
                   bool reverse) {
    const std::string source = path + "RETURN DISTINCT " + returns;
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + "() FROM (" + source + ")");
    ASSERT_EQ(parsed.size(), 1u);
    Binder binder(context.get());
    std::unique_ptr<BoundStatement> statement;
    ASSERT_NO_THROW(statement = binder.bind(*parsed[0]));
    ASSERT_NE(statement, nullptr);
    const auto& boundCopy = statement->constCast<BoundCopyFrom>();
    EXPECT_TRUE(boundCopy.createsExtendedIndex());
    EXPECT_FALSE(boundCopy.isCreateIndex());  // Insert materialized edges.
    const auto* copy = boundCopy.getInfo();
    ASSERT_NE(copy->source, nullptr);
    const auto columns = copy->getSourceColumns();
    ASSERT_EQ(columns.size(), 2u);
    const std::vector<std::string> orderedNames = reverse
        ? std::vector<std::string>{"post", "message"}
        : std::vector<std::string>{"message", "post"};
    const auto* catalog = context->getCatalog();
    const auto* transaction = context->getTransaction();
    const auto commentID = catalog->getTableCatalogEntry(transaction, "COMMENT")
                               ->getTableID();
    const auto postID = catalog->getTableCatalogEntry(transaction, "POST")
                            ->getTableID();
    for (size_t i = 0; i < columns.size(); ++i) {
      ASSERT_EQ(columns[i]->getDataType().getLogicalTypeID(),
                common::LogicalTypeID::NODE);
      ASSERT_EQ(columns[i]->expressionType, common::ExpressionType::PATTERN);
      const auto& node = columns[i]->constCast<NodeExpression>();
      EXPECT_EQ(node.getVariableName(), orderedNames[i]);
      const auto ids = node.getTableIDs();
      const auto expected = orderedNames[i] == "message"
          ? std::set<common::table_id_t>{commentID, postID}
          : std::set<common::table_id_t>{postID};
      EXPECT_EQ((std::set<common::table_id_t>{ids.begin(), ids.end()}), expected);
    }

    const auto& regular = copy->source->constCast<BoundQueryScanSource>()
                              .statement->constCast<BoundRegularQuery>();
    ASSERT_EQ(regular.getNumSingleQueries(), 1u);
    const auto* query = regular.getSingleQuery(0);
    ASSERT_EQ(query->getNumQueryParts(), 1u);
    const auto* part = query->getQueryPart(0);
    ASSERT_TRUE(part->hasProjectionBody());
    const auto* projection = part->getProjectionBody();
    ASSERT_TRUE(projection->isDistinct());
    EXPECT_FALSE(projection->hasAggregateExpressions());
    const auto projected = projection->getProjectionExpressions();
    ASSERT_EQ(projected.size(), 2u);
    for (size_t i = 0; i < projected.size(); ++i) {
      EXPECT_EQ(projected[i]->getDataType().getLogicalTypeID(),
                common::LogicalTypeID::NODE);
      EXPECT_EQ(projected[i]->getUniqueName(), columns[i]->getUniqueName());
    }

    ASSERT_EQ(part->getNumReadingClause(), 1u);
    ASSERT_EQ(part->getReadingClause(0)->getClauseType(), common::ClauseType::MATCH);
    const auto& match = part->getReadingClause(0)->cast<BoundMatchClause>();
    const auto* graphs = match.getQueryGraphCollection();
    ASSERT_EQ(graphs->getNumQueryGraphs(), 1u);
    const auto* graph = graphs->getQueryGraph(0);
    ASSERT_EQ(graph->getNumQueryNodes(), 2u);
    ASSERT_EQ(graph->getNumQueryRels(), 1u);
    const auto edge = graph->getQueryRel(0);
    ASSERT_TRUE(edge->isRecursive());
    ASSERT_NE(edge->getRecursiveInfo(), nullptr);
    ASSERT_NE(edge->getRecursiveInfo()->bindData, nullptr);
    EXPECT_EQ(edge->getSrcNode()->getVariableName(), "message");
    EXPECT_EQ(edge->getDstNode()->getVariableName(), "post");
    EXPECT_EQ(edge->getRecursiveInfo()->bindData->lowerBound, 0u);
    EXPECT_EQ(edge->getRecursiveInfo()->bindData->upperBound,
              std::numeric_limits<uint32_t>::max());
    const auto sourceChildIDs =
        catalog->getRelGroupEntry(transaction, "REPLYOF")->getRelTableIDs();
    const auto boundSourceIDs = edge->getTableIDs();
    ASSERT_EQ(sourceChildIDs.size(), 2u);
    EXPECT_EQ((std::set<common::table_id_t>{boundSourceIDs.begin(), boundSourceIDs.end()}),
              (std::set<common::table_id_t>{sourceChildIDs.begin(), sourceChildIDs.end()}));

    ASSERT_NE(copy->extraInfo, nullptr);
    const auto& extra = copy->extraInfo->constCast<ExtraBoundCopyRelInfo>();
    ASSERT_TRUE(extra.isRelGroupEdgeFill());
    const auto targetIDs =
        catalog->getRelGroupEntry(transaction, target)->getRelTableIDs();
    ASSERT_EQ(targetIDs.size(), 2u);
    ASSERT_EQ(extra.relGroupTargetTableIDs.size(), 2u);
    EXPECT_EQ((std::set<common::table_id_t>{extra.relGroupTargetTableIDs.begin(),
                                         extra.relGroupTargetTableIDs.end()}),
              (std::set<common::table_id_t>{targetIDs.begin(), targetIDs.end()}));
    std::set<std::pair<common::table_id_t, common::table_id_t>> routedPairs;
    for (const auto tableID : extra.relGroupTargetTableIDs) {
      const auto& child = catalog->getTableCatalogEntry(transaction, tableID)
                              ->cast<catalog::RelTableCatalogEntry>();
      routedPairs.emplace(child.getSrcTableID(), child.getDstTableID());
    }
    const std::set<std::pair<common::table_id_t, common::table_id_t>> expectedPairs =
        reverse ? decltype(routedPairs){{postID, commentID}, {postID, postID}}
                : decltype(routedPairs){{commentID, postID}, {postID, postID}};
    EXPECT_EQ(routedPairs, expectedPairs);

    const auto entries = catalog->getExtendedIndexEntries(transaction);
    ASSERT_FALSE(entries.empty());
    for (const auto* entry : entries) {
      const auto& info = entry->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
      EXPECT_EQ(info.getSourceQuery(), source);
      EXPECT_EQ(info.getRecursiveRelLowerBound(), 0u);
      EXPECT_EQ(info.getRecursiveRelUpperBound(),
                std::numeric_limits<uint32_t>::max());
      const auto& pattern = info.getPatternIR();
      const auto src = pattern.nodeUniqNameToPos.find(info.getSrcNodeUniqueName());
      const auto dst = pattern.nodeUniqNameToPos.find(info.getDstNodeUniqueName());
      ASSERT_NE(src, pattern.nodeUniqNameToPos.end());
      ASSERT_NE(dst, pattern.nodeUniqNameToPos.end());
      EXPECT_EQ(pattern.nodesInfo[src->second].varName, orderedNames[0]);
      EXPECT_EQ(pattern.nodesInfo[dst->second].varName, orderedNames[1]);
    }
  }

  void expectRejected(const std::string& target, const std::string& source) {
    const auto parsed = parser::Parser::parseQuery(
        "FILL " + target + "() FROM (" + source + ")");
    Binder binder(context.get());
    EXPECT_ANY_THROW(binder.bind(*parsed[0]));
    EXPECT_TRUE(context->getCatalog()->getExtendedIndexEntries(
        context->getTransaction()).empty());
  }

  const std::string path =
      "MATCH (post:POST)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST) ";
  std::unique_ptr<main::MetadataManager> metadata;
  std::unique_ptr<main::ClientContext> context;
};

TEST_F(FillRecursiveGroupMetadata, PrimaryKeyOutputsKeepTypedDistinctAndBothRoutes) {
  expectGroup("ROOT_POST", "message.id, post.id", false);
}

TEST_F(FillRecursiveGroupMetadata, OriginalPrimaryKeyFillPreparesFromFreshContext) {
  // Exercise the public preparation path, including logical planning. In
  // particular, do not pre-bind the FILL and populate its index metadata.
  auto freshContext = std::make_unique<main::ClientContext>(metadata.get());
  ASSERT_TRUE(freshContext->getCatalog()->getExtendedIndexEntries(
      freshContext->getTransaction()).empty());
  const std::string query = "FILL ROOT_POST() FROM (" + path +
      "RETURN DISTINCT message.id, post.id)";
  std::unique_ptr<main::PreparedStatement> prepared;
  ASSERT_NO_THROW(prepared = freshContext->prepare(query));
  ASSERT_NE(prepared, nullptr);
  ASSERT_TRUE(prepared->isSuccess()) << prepared->getErrorMessage() << "\n" << query;
  ASSERT_NE(prepared->logicalPlan, nullptr);

  // Convert the logical plan to PB only; constructing load_edge operators
  // neither evaluates their input nor writes any graph storage.
  std::unique_ptr<::physical::PhysicalPlan> physicalPlan;
  ASSERT_NO_THROW({
    auto aliases = std::make_shared<gopt::GAliasManager>(*prepared->logicalPlan);
    gopt::GPhysicalConvertor converter(aliases, freshContext->getCatalog());
    physicalPlan = converter.convert(*prepared->logicalPlan);
  });
  ASSERT_NE(physicalPlan, nullptr);
  std::set<std::pair<common::table_id_t, common::table_id_t>> routedPairs;
  std::set<int32_t> endpointAliases;
  std::vector<int32_t> orderedEndpointAliases;
  size_t loadEdges = 0;
  for (const auto& physicalOp : physicalPlan->plan()) {
    if (!physicalOp.opr().has_load_edge()) continue;
    ++loadEdges;
    const auto& load = physicalOp.opr().load_edge();
    EXPECT_FALSE(load.is_create_index());
    const auto& edgeType = load.edge_type();
    ASSERT_TRUE(edgeType.src_type_name().has_id());
    ASSERT_TRUE(edgeType.dst_type_name().has_id());
    routedPairs.emplace(edgeType.src_type_name().id(),
                        edgeType.dst_type_name().id());
    ASSERT_EQ(load.property_mappings_size(), 2);
    std::vector<int32_t> currentAliases;
    for (const auto& mapping : load.property_mappings()) {
      ASSERT_EQ(mapping.data().operators_size(), 1);
      const auto& operand = mapping.data().operators(0);
      ASSERT_TRUE(operand.has_var());
      EXPECT_FALSE(operand.var().has_property());
      ASSERT_TRUE(operand.var().tag().has_id());
      const auto alias = operand.var().tag().id();
      EXPECT_GE(alias, 0);
      endpointAliases.insert(alias);
      currentAliases.push_back(alias);
    }
    if (loadEdges == 1) orderedEndpointAliases = currentAliases;
    else EXPECT_EQ(currentAliases, orderedEndpointAliases);
  }
  EXPECT_EQ(loadEdges, 2u);
  EXPECT_EQ(endpointAliases.size(), 2u);
  const auto* catalog = freshContext->getCatalog();
  const auto* transaction = freshContext->getTransaction();
  const auto commentID = catalog->getTableCatalogEntry(transaction, "COMMENT")
                             ->getTableID();
  const auto postID = catalog->getTableCatalogEntry(transaction, "POST")
                          ->getTableID();
  EXPECT_EQ(routedPairs,
            (decltype(routedPairs){{commentID, postID}, {postID, postID}}));

  // Inspect any explicit endpoint projection by alias, independently of its
  // position. Optimizers may remove redundant projects; when present, these
  // mappings must carry whole vertices, not their scalar id properties.
  for (const auto& physicalOp : physicalPlan->plan()) {
    if (!physicalOp.opr().has_project()) continue;
    for (const auto& mapping : physicalOp.opr().project().mappings()) {
      if (!endpointAliases.contains(mapping.alias().value())) continue;
      ASSERT_EQ(mapping.expr().operators_size(), 1);
      const auto& operand = mapping.expr().operators(0);
      ASSERT_TRUE(operand.has_var());
      EXPECT_FALSE(operand.var().has_property());
      bool foundNodeMetadata = false;
      for (const auto& metadata : physicalOp.meta_data()) {
        if (metadata.alias() != mapping.alias().value()) continue;
        ASSERT_TRUE(metadata.type().has_graph_type());
        EXPECT_EQ(metadata.type().graph_type().element_opt(),
                  ::common::GraphDataType::VERTEX);
        foundNodeMetadata = true;
      }
      EXPECT_TRUE(foundNodeMetadata);
    }
  }

  // Use the actual compiled PB above, not a hand-built operator sequence.
  // Label insertion order matches the compiler fixture so PB label IDs refer
  // to the same types. Schema and Build construct metadata/operators only.
  Schema storageSchema;
  storageSchema.AddVertexLabel("COMMENT", {DataType::INT64}, {"value"},
                               {{DataType::INT64, "id", 0}});
  storageSchema.AddVertexLabel("POST", {DataType::INT64}, {"value"},
                               {{DataType::INT64, "id", 0}});
  storageSchema.AddEdgeLabel("COMMENT", "COMMENT", "REPLYOF", {}, {});
  storageSchema.AddEdgeLabel("COMMENT", "POST", "REPLYOF", {}, {});
  storageSchema.AddEdgeLabel("COMMENT", "POST", "ROOT_POST", {}, {});
  storageSchema.AddEdgeLabel("POST", "POST", "ROOT_POST", {}, {});
  storageSchema.AddEdgeLabel("POST", "COMMENT", "POST_ROOT", {}, {});
  storageSchema.AddEdgeLabel("POST", "POST", "POST_ROOT", {}, {});
  storageSchema.AddEdgeLabel("COMMENT", "POST", "INCOMPLETE_ROOT", {}, {});
  storageSchema.AddEdgeLabel("COMMENT", "COMMENT", "INCOMPLETE_ROOT", {}, {});
  ASSERT_EQ(storageSchema.get_vertex_label_id("COMMENT"), commentID);
  ASSERT_EQ(storageSchema.get_vertex_label_id("POST"), postID);

  execution::ops::VariadicRelBuildOprBuilder builder;
  const auto opKinds = builder.GetOpKinds();
  ASSERT_FALSE(opKinds.empty());
  size_t builtVariadicOperators = 0;
  for (int start = 0;
       start + static_cast<int>(opKinds.size()) <= physicalPlan->plan_size();
       ++start) {
    bool matches = true;
    for (size_t offset = 0; offset < opKinds.size(); ++offset) {
      if (physicalPlan->plan(start + static_cast<int>(offset))
              .opr().op_kind_case() != opKinds[offset]) {
        matches = false;
        break;
      }
    }
    if (!matches) continue;
    auto result = builder.Build(storageSchema, execution::ContextMeta{},
                                *physicalPlan, start);
    ASSERT_TRUE(result.has_value()) << physicalPlan->DebugString();
    if (result.value().first == nullptr) continue;
    EXPECT_EQ(result.value().first->get_operator_name(),
              "BuildVariadicRelIndexOpr");
    ++builtVariadicOperators;
    for (const auto alias : endpointAliases) {
      ASSERT_TRUE(result.value().second.exist(alias));
      EXPECT_EQ(result.value().second.get(alias), DataType(DataTypeId::kVertex));
    }
  }
  ASSERT_GT(builtVariadicOperators, 0u)
      << "The original FILL must retain the variadic build fast path.\n"
      << physicalPlan->DebugString();
}

TEST_F(FillRecursiveGroupMetadata, ReversePrimaryKeyOutputsFollowReverseGroup) {
  expectGroup("POST_ROOT", "post.id, message.id", true);
}

TEST_F(FillRecursiveGroupMetadata, NativeNodeOutputsKeepTheirFullLabelIdentity) {
  expectGroup("ROOT_POST", "message, post", false);
}

TEST_F(FillRecursiveGroupMetadata, NonPrimarySourcePropertyCannotBecomeIdentity) {
  expectRejected("ROOT_POST", path + "RETURN DISTINCT message.value, post.id");
}

TEST_F(FillRecursiveGroupMetadata, NonPrimaryDestinationPropertyCannotBecomeIdentity) {
  expectRejected("ROOT_POST", path + "RETURN DISTINCT message.id, post.value");
}

TEST_F(FillRecursiveGroupMetadata, ReverseOutputCannotUseForwardTargetGroup) {
  expectRejected("ROOT_POST", path + "RETURN DISTINCT post.id, message.id");
}

TEST_F(FillRecursiveGroupMetadata, GroupCannotDropPostZeroHopPartition) {
  expectRejected("INCOMPLETE_ROOT", path + "RETURN DISTINCT message.id, post.id");
}

TEST_F(FillRecursiveGroupMetadata, EarlierScalarDistinctCannotRecoverLostLabels) {
  expectRejected("ROOT_POST", path +
      "WITH DISTINCT message.id AS src, post.id AS dst RETURN src, dst");
}

TEST_F(FillRecursiveGroupMetadata, DynamicLabelFilterCannotAdvertiseWholeGroup) {
  expectRejected("ROOT_POST", path +
      "WITH message, post WHERE label(message) = 'COMMENT' RETURN message, post");
}

}  // namespace
}  // namespace neug::binder
