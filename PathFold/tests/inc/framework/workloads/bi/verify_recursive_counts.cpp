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
#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "framework/test_common.h"
#include "framework/workloads/bi/validation.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/storages/csr/generic_view_utils.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
}
}  // namespace

int main(int argc, char** argv) {
  if ((argc != 2 && argc != 3) || std::filesystem::exists(argv[1]))
    return 2;
  const size_t independent_paths = argc == 3 ? std::stoull(argv[2]) : 0;
  const std::filesystem::path path(argv[1]);
  int code = 0;
  try {
    neug::NeugDB db;
    require(db.Open(path.string(), 4, neug::DBMode::READ_WRITE, "gopt", false,
                    true, false, false),
            "Open failed");
    auto conn = db.Connect();
    auto query = [&](const std::string& text) {
      require(inc_test::execute(*conn, text), text);
    };
    for (const auto* label : {"PERSON", "FORUM", "POST", "COMMENT"})
      query("CREATE NODE TABLE " + std::string(label) +
            "(id INT64 PRIMARY KEY)");
    query("CREATE NODE TABLE PLACE(id INT64 PRIMARY KEY, name STRING)");
    query("CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON, creationDate TIMESTAMP)");
    query("CREATE REL TABLE ISLOCATEDIN(FROM PERSON TO PLACE, creationDate TIMESTAMP)");
    query("CREATE REL TABLE ISPARTOF(FROM PLACE TO PLACE)");
    query(
        "CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST, creationDate "
        "TIMESTAMP)");
    query(
        "CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT, FROM COMMENT TO "
        "POST, creationDate TIMESTAMP)");
    query(
        "CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO "
        "PERSON, creationDate TIMESTAMP)");
    query("CREATE REL TABLE CHECK_PARENT(FROM COMMENT TO POST, MANY_ONE)");
    query(
        "CREATE "
        "(:PERSON{id:1}),(:PERSON{id:2}),(:PERSON{id:3}),(:FORUM{id:1}),(:"
        "FORUM{id:2}),(:FORUM{id:3})");
    query(
        "CREATE "
        "(:POST{id:10}),(:POST{id:11}),(:COMMENT{id:10}),(:COMMENT{id:11}),(:"
        "COMMENT{id:12}),(:COMMENT{id:13}),(:COMMENT{id:14})");
    query("CREATE (:PLACE{id:10,name:'city'}),(:PLACE{id:100,name:'country'})");
    query(
        "MATCH (p:PERSON),(c:PLACE) WHERE c.id=10 CREATE "
        "(p)-[:ISLOCATEDIN{creationDate:TIMESTAMP('2012-01-01')}]->(c)");
    query(
        "MATCH (c:PLACE),(p:PLACE) WHERE c.id=10 AND p.id=100 CREATE "
        "(c)-[:ISPARTOF]->(p)");
    query(
        "MATCH (f:FORUM),(p:PERSON) WHERE f.id<3 AND p.id<3 CREATE "
        "(f)-[:HASMEMBER{creationDate:TIMESTAMP('2012-01-01')}]->(p)");
    auto edge = [&](const std::string& src, int source, const std::string& rel,
                    const std::string& dst, int destination) {
      query("MATCH (a:" + src + "),(b:" + dst +
            ") WHERE a.id=" + std::to_string(source) + " AND b.id=" +
            std::to_string(destination) + " CREATE (a)-[:" + rel +
            "{creationDate:TIMESTAMP('2012-01-01')}]->(b)");
    };
    // Shared roots, duplicate relationships and a diamond create multiple
    // witnesses for one distinct message. IDs overlap across message labels.
    for (const auto& [f, p] :
         std::vector<std::pair<int, int>>{{1, 10}, {1, 10}, {1, 11}, {2, 10}})
      edge("FORUM", f, "CONTAINEROF", "POST", p);
    for (const auto& [c, label, p] :
         std::vector<std::tuple<int, std::string, int>>{{10, "POST", 10},
                                                        {11, "POST", 10},
                                                        {12, "COMMENT", 10},
                                                        {12, "COMMENT", 11},
                                                        {13, "COMMENT", 12},
                                                        {14, "POST", 11}})
      edge("COMMENT", c, "REPLYOF", label, p);
    for (const auto& [label, m, p] :
         std::vector<std::tuple<std::string, int, int>>{{"POST", 10, 1},
                                                        {"POST", 11, 2},
                                                        {"COMMENT", 10, 1},
                                                        {"COMMENT", 11, 2},
                                                        {"COMMENT", 12, 1},
                                                        {"COMMENT", 12, 1},
                                                        {"COMMENT", 12, 2},
                                                        {"COMMENT", 13, 3},
                                                        {"COMMENT", 14, 2}})
      edge(label, m, "HASCREATOR", "PERSON", p);
    // Enough independent carrier keys to exercise real worker partitions.
    inc_test::DirectMutator fixture(db);
    const auto forumLabel = db.schema().get_vertex_label_id("FORUM");
    const auto postLabel = db.schema().get_vertex_label_id("POST");
    neug::vid_t postVertex;
    require(db.graph().get_lid(postLabel, neug::Property::from_int64(10),
                               postVertex, 0),
            "fixture root missing");
    std::vector<
        std::tuple<neug::vid_t, neug::vid_t, std::vector<neug::Property>>>
        containers;
    for (int64_t id = 1000; id < 2024; ++id) {
      neug::vid_t forumVertex;
      require(fixture.interface().AddVertex(
                  forumLabel, neug::Property::from_int64(id), {}, forumVertex),
              "fixture carrier insertion");
      containers.emplace_back(
          forumVertex, postVertex,
          std::vector<neug::Property>{
              neug::Property::from_datetime(neug::DateTime("2012-01-01"))});
    }
    require(fixture.interface()
                .BatchAddEdges(forumLabel, postLabel,
                               db.schema().get_edge_label_id("CONTAINEROF"),
                               containers)
                .ok(),
            "fixture containers");
    if (independent_paths) {
      const auto comment = db.schema().get_vertex_label_id("COMMENT");
      const auto person = db.schema().get_vertex_label_id("PERSON");
      const auto container = db.schema().get_edge_label_id("CONTAINEROF");
      const auto reply = db.schema().get_edge_label_id("REPLYOF");
      const auto creator = db.schema().get_edge_label_id("HASCREATOR");
      neug::vid_t author;
      require(db.graph().get_lid(person, neug::Property::from_int64(1), author, 0), "wide author");
      using Edges = std::vector<std::tuple<neug::vid_t, neug::vid_t, std::vector<neug::Property>>>;
      Edges root_edges, reply_posts, reply_comments, post_authors, comment_authors;
      const std::vector<neug::Property> properties{
          neug::Property::from_datetime(neug::DateTime("2012-01-01"))};
      for (size_t i = 0; i < independent_paths; ++i) {
        const auto oid = int64_t{1000000} + static_cast<int64_t>(i) * 2;
        neug::vid_t forum, post, parent, child;
        require(fixture.interface().AddVertex(forumLabel, neug::Property::from_int64(oid), {}, forum), "wide forum");
        require(fixture.interface().AddVertex(postLabel, neug::Property::from_int64(oid), {}, post), "wide post");
        require(fixture.interface().AddVertex(comment, neug::Property::from_int64(oid), {}, parent), "wide parent");
        require(fixture.interface().AddVertex(comment, neug::Property::from_int64(oid + 1), {}, child), "wide child");
        root_edges.emplace_back(forum, post, properties);
        reply_posts.emplace_back(parent, post, properties);
        reply_comments.emplace_back(child, parent, properties);
        post_authors.emplace_back(post, author, properties);
        comment_authors.emplace_back(parent, author, properties);
        comment_authors.emplace_back(child, author, properties);
      }
      for (const auto& [source, destination, edge, rows] :
           std::vector<std::tuple<neug::label_t, neug::label_t, neug::label_t, const Edges*>>{
               {forumLabel, postLabel, container, &root_edges},
               {comment, postLabel, reply, &reply_posts},
               {comment, comment, reply, &reply_comments},
               {postLabel, person, creator, &post_authors},
               {comment, person, creator, &comment_authors}})
        require(fixture.interface().BatchAddEdges(source, destination, edge, *rows).ok(), "wide paths");
      std::cout << "RECURSIVE_WIDE_PATHS count=" << independent_paths << std::endl;
    }
    // The combined Exp-4 BI4 session: ROOT_POST plus both BI4 indexes.
    const auto* spec = inc_test::findIndexSpec("bi4c");
    require(spec && inc_test::setupIndex(*conn, *spec), "BI4 setup");
    auto planner = std::dynamic_pointer_cast<neug::GOptPlanner>(db.GetPlanner());
    require(planner != nullptr, "GOpt planner");
    auto* catalog = planner->getClientContext()->getCatalog();
    const auto* group = catalog->getRelGroupEntry(
        &neug::Constants::DEFAULT_TRANSACTION, "REPLYOF");
    std::vector<neug::catalog::TableCatalogEntry*> groupEntries;
    for (auto id : group->getRelTableIDs())
      groupEntries.push_back(catalog->getTableCatalogEntry(
          &neug::Constants::DEFAULT_TRANSACTION, id));
    require(!neug::catalog::hasSchemaUniqueVariadicParent(groupEntries),
            "relation-group children do not prove a shared parent constraint");
    auto* singleParent = catalog->getTableCatalogEntry(
        &neug::Constants::DEFAULT_TRANSACTION, "CHECK_PARENT");
    require(neug::catalog::hasSchemaUniqueVariadicParent({singleParent}),
            "MANY_ONE relation proves a single outgoing parent");
    bool sawRootPost = false;
    for (const auto* entry : catalog->getExtendedIndexEntries(
             &neug::Constants::DEFAULT_TRANSACTION)) {
      const auto* index = entry->constPtrCast<neug::catalog::IndexCatalogEntry>();
      const auto& aux = index->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
      if (aux.getTableName() != "ROOT_POST") continue;
      sawRootPost = true;
      require(aux.requiresSourceRecompute(),
              "recursive FILL must record missing schema uniqueness at declaration");
    }
    require(sawRootPost, "ROOT_POST FILL declaration");
    require(inc_test::bi::validateIndependentCounts(db, *spec, "initial"),
            "initial oracle");
    inc_test::DirectMutator mutator(db);
    bool ok = false;
    const auto original = inc_test::snapshot(*conn, *spec, ok);
    require(ok, "original snapshot");
    if (std::getenv("NEUG_VERIFY_LARGE_RECURSIVE_BATCH")) {
      const auto bulkGroup = std::find_if(
          spec->edge_groups.begin(), spec->edge_groups.end(),
          [](const auto& group) {
            return group.name == "REPLYOF_COMMENT_COMMENT";
          });
      require(bulkGroup != spec->edge_groups.end(), "missing recursive batch group");
      inc_test::EdgeSample bulk(bulkGroup->variants.size());
      for (size_t i = 0; i < bulkGroup->variants.size(); ++i)
        if (bulkGroup->variants[i].source_label == "COMMENT" &&
            bulkGroup->variants[i].destination_label == "COMMENT")
          bulk[i].assign(4096, inc_test::EdgeRow{{"14", "11", "2012-01-01 00:00:00"}});
      require(inc_test::sampleSize(bulk) == 4096, "recursive batch fixture");
      require(inc_test::insertEdges(mutator, *bulkGroup, bulk), "large recursive INSERT");
      require(inc_test::bi::validateIndependentCounts(db, *spec, "large recursive insert"),
              "large recursive INSERT oracle");
      require(inc_test::deleteEdges(mutator, *bulkGroup, bulk), "large recursive DELETE");
      const auto restored = inc_test::snapshot(*conn, *spec, ok);
      require(ok && inc_test::compareSnapshots(restored, original,
                                                "large recursive batch restores"),
              "large recursive restore");
    }
    const auto containerGroupIt = std::find_if(
        spec->edge_groups.begin(), spec->edge_groups.end(),
        [](const auto& group) { return group.name == "CONTAINEROF_FORUM_POST"; });
    require(containerGroupIt != spec->edge_groups.end(),
            "missing BI4 CONTAINEROF mutation group");
    const auto& containerGroup = *containerGroupIt;
    const inc_test::EdgeSample oneDuplicate{
        {inc_test::EdgeRow{{"1", "10", "2012-01-01 00:00:00"}}}};
    // The endpoint-only helper deletes all parallel matches. Select one
    // physical CSR slot here to exercise deletion of just one witness.
    const auto containerLabel = db.schema().get_edge_label_id("CONTAINEROF");
    neug::vid_t forumVertex;
    require(db.graph().get_lid(forumLabel, neug::Property::from_int64(1),
                               forumVertex, 0),
            "fixture forum missing");
    const auto outgoing = db.graph().GetGenericOutgoingGraphView(
        forumLabel, postLabel, containerLabel, 0);
    const auto incoming = db.graph().GetGenericIncomingGraphView(
        postLabel, forumLabel, containerLabel, 0);
    bool deletedOne = false;
    const auto adjacent = outgoing.get_edges(forumVertex);
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
      if (edge.get_vertex() != postVertex)
        continue;
      neug::execution::EdgeRecord record;
      record.src = forumVertex;
      record.dst = postVertex;
      record.dir = neug::execution::Direction::kOut;
      record.prop = edge.get_data_ptr();
      const auto offsets = neug::record_to_csr_offset_pair(
          outgoing, incoming, record,
          db.schema()
              .get_edge_schema(forumLabel, postLabel, containerLabel)
              ->properties);
      require(
          mutator.interface()
              .BatchDeleteEdges(forumLabel, postLabel, containerLabel,
                                std::vector<std::pair<neug::vid_t, int32_t>>{
                                    {forumVertex, offsets.first}},
                                std::vector<std::pair<neug::vid_t, int32_t>>{
                                    {postVertex, offsets.second}})
              .ok(),
          "partial physical duplicate DELETE");
      deletedOne = true;
      break;
    }
    require(deletedOne, "missing parallel physical edge");
    // The current BI4 source counts physical paths, so removing one of two
    // parallel CONTAINEROF edges changes its count. Compare against a fresh
    // evaluation of that source instead of expecting an unchanged snapshot.
    require(inc_test::bi::validateIndependentCounts(
                db, *spec, "one parallel container removed"),
            "partial physical-edge count");
    require(inc_test::insertEdges(mutator, containerGroup, oneDuplicate),
            "partial duplicate INSERT");
    for (const auto& group : spec->edge_groups) {
      const auto sample = inc_test::sampleEdges(db, *conn, group, 100, 42, ok);
      require(ok, "sample");
      for (int repeat = 0; repeat < 2; ++repeat) {
        require(inc_test::deleteEdges(mutator, group, sample), "DELETE");
        require(inc_test::bi::validateIndependentCounts(db, *spec, "deleted"),
                "DELETE oracle");
        const auto deleted = inc_test::snapshot(*conn, *spec, ok);
        require(ok, "deleted snapshot");
        require(inc_test::insertEdges(mutator, group, sample), "INSERT");
        require(inc_test::bi::validateIndependentCounts(db, *spec, "restored"),
                "INSERT oracle");
        auto restored = inc_test::snapshot(*conn, *spec, ok);
        require(ok && inc_test::compareSnapshots(restored, original,
                                                 "INSERT restores original"),
                "restore");
        require(inc_test::deleteEdges(mutator, group, sample),
                "reference DELETE");
        require(inc_test::cleanupIndex(db, *conn, spec) &&
                    inc_test::setupIndex(*conn, *spec),
                "fresh FILL");
        mutator.refresh();
        const auto rebuilt = inc_test::snapshot(*conn, *spec, ok);
        require(ok && inc_test::compareSnapshots(deleted, rebuilt,
                                                 "DELETE == fresh FILL"),
                "fresh result");
        require(inc_test::insertEdges(mutator, group, sample),
                "reference INSERT");
        require(inc_test::bi::validateIndependentCounts(db, *spec,
                                                        "reference-restored"),
                "reference oracle");
      }
      std::cout << "PASS BI4 distinct recursive source " << group.name
                << std::endl;
    }
    const auto rollbackGroupIt = std::find_if(
        spec->edge_groups.begin(), spec->edge_groups.end(),
        [](const auto& group) { return group.name == "REPLYOF_COMMENT_COMMENT"; });
    require(rollbackGroupIt != spec->edge_groups.end(),
            "missing BI4 REPLYOF mutation group");
    const auto& rollbackGroup = *rollbackGroupIt;
    const auto allReplies =
        inc_test::sampleEdges(db, *conn, rollbackGroup, 100, 42, ok);
    require(ok, "rollback sample");
    const auto base = inc_test::baseEdgeFingerprint(db, rollbackGroup);
    require(setenv("NEUG_TEST_FAIL_SOURCE_REFRESH", "1", 1) == 0,
            "enable failure injection");
    bool succeeded = false;
    try {
      succeeded = inc_test::deleteEdges(mutator, rollbackGroup, allReplies);
    } catch (const std::exception&) {}
    unsetenv("NEUG_TEST_FAIL_SOURCE_REFRESH");
    require(!succeeded, "source failure did not abort");
    require(base == inc_test::baseEdgeFingerprint(db, rollbackGroup),
            "rollback base graph");
    require(
        inc_test::bi::validateIndependentCounts(db, *spec, "after-rollback"),
        "rollback index oracle");
    const auto rolledBack = inc_test::snapshot(*conn, *spec, ok);
    require(ok && inc_test::compareSnapshots(rolledBack, original,
                                             "failed refresh rolls back"),
            "rollback snapshot");
    std::cout << "PASS BI4 partitioned source rollback" << std::endl;
    const inc_test::EdgeSample diamondBranch{{inc_test::EdgeRow{{"12", "11", "2012-01-01"}}}};
    require(inc_test::deleteEdges(mutator, rollbackGroup, diamondBranch), "remove second parent");
    require(inc_test::bi::validateIndependentCounts(db, *spec, "forest"), "forest oracle");
    const auto forestResult = inc_test::snapshot(*conn, *spec, ok);
    require(ok && inc_test::compareSnapshots(original, forestResult, "diamond becomes forest"), "forest transition");
    require(inc_test::insertEdges(mutator, rollbackGroup, diamondBranch), "restore second parent");
    require(inc_test::bi::validateIndependentCounts(db, *spec, "diamond-restored"), "forest invalidation oracle");
    require(inc_test::deleteEdges(mutator, rollbackGroup, diamondBranch), "forest for bounded checks");
    // Rebuild while the graph is a forest. The relation group has no
    // schema-wide single-parent constraint, so a later second parent must
    // still be accepted and maintained correctly.
    require(inc_test::cleanupIndex(db, *conn, spec) &&
                inc_test::setupIndex(*conn, *spec),
            "fresh forest FILL");
    mutator.refresh();
    require(inc_test::insertEdges(mutator, rollbackGroup, diamondBranch),
            "second parent after forest FILL");
    require(inc_test::bi::validateIndependentCounts(
                db, *spec, "second-parent-after-forest-fill"),
            "second-parent oracle");
    require(inc_test::deleteEdges(mutator, rollbackGroup, diamondBranch),
            "restore forest after second parent");
    require(inc_test::cleanupIndex(db, *conn, spec), "paper cleanup");
    auto bounded = *spec;
    bounded.name = "bounded_distinct";
    bounded.snapshot_queries = {"MATCH(f:FORUM)-[e:BOUNDED_COUNT]->(p:PERSON) RETURN f.id,p.id,e.n"};
    bounded.cleanup_queries = {"DROP TABLE IF EXISTS BOUNDED_COUNT"};
    for (int variant = 0; variant < 4; ++variant) {
      const auto upper = variant == 0 ? "0" : "1";
      const std::string count = variant == 2 ? "person" : "message";
      const std::string predicate = variant == 3 ? " WHERE person.id=1 " : " ";
      const std::string fill = "FILL BOUNDED_COUNT() FROM (MATCH "
          "(forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0.." + std::string(upper) +
          "]-(message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON)" + predicate +
          "RETURN forum.id,person.id,count(DISTINCT " + count + "))";
      auto setup = [&]() {
        query("CREATE REL TABLE BOUNDED_COUNT(FROM FORUM TO PERSON,n INT64)");
        query(fill);
        mutator.refresh();
      };
      setup();
      const auto originalBounded = inc_test::snapshot(*conn, bounded, ok);
      require(ok, "bounded snapshot");
      if (variant == 1 && std::getenv("NEUG_VERIFY_LARGE_RECURSIVE_BATCH")) {
        inc_test::EdgeSample bulk(rollbackGroup.variants.size());
        for (size_t i = 0; i < rollbackGroup.variants.size(); ++i)
          if (rollbackGroup.variants[i].source_label == "COMMENT" &&
              rollbackGroup.variants[i].destination_label == "COMMENT")
            bulk[i].assign(4096, inc_test::EdgeRow{{"14", "11", "2012-01-01 00:00:00"}});
        require(inc_test::sampleSize(bulk) == 4096, "bounded batch fixture");
        require(inc_test::insertEdges(mutator, rollbackGroup, bulk),
                "bounded large INSERT");
        require(inc_test::deleteEdges(mutator, rollbackGroup, bulk),
                "bounded large DELETE");
        const auto restored = inc_test::snapshot(*conn, bounded, ok);
        require(ok && inc_test::compareSnapshots(restored, originalBounded,
                                                  "bounded large batch restores"),
                "bounded large restore");
      }
      const auto& group = rollbackGroup;
      const auto sample = inc_test::sampleEdges(db, *conn, group, 100, 42, ok);
      require(ok && inc_test::deleteEdges(mutator, group, sample), "bounded DELETE");
      const auto deletedBounded = inc_test::snapshot(*conn, bounded, ok);
      require(ok && inc_test::cleanupIndex(db, *conn, &bounded), "bounded cleanup");
      setup();
      const auto rebuiltBounded = inc_test::snapshot(*conn, bounded, ok);
      require(ok && inc_test::compareSnapshots(deletedBounded, rebuiltBounded,
          "bounded/guarded DELETE == fresh FILL"), "bounded rebuild");
      require(inc_test::insertEdges(mutator, group, sample), "bounded INSERT");
      const auto restoredBounded = inc_test::snapshot(*conn, bounded, ok);
      require(ok && inc_test::compareSnapshots(originalBounded, restoredBounded,
          "bounded/guarded restore"), "bounded restore");
      require(inc_test::cleanupIndex(db, *conn, &bounded), "bounded final cleanup");
    }
    require(inc_test::insertEdges(mutator, rollbackGroup, diamondBranch), "restore fixture topology");
    std::cout << "RECURSIVE_COUNT_BOUNDARIES PASS" << std::endl;
    conn->Close();
    conn.reset();
    db.Close();
  } catch (const std::exception& error) {
    std::cerr << error.what() << std::endl;
    code = 1;
  }
  std::filesystem::remove_all(path);
  return code;
}
