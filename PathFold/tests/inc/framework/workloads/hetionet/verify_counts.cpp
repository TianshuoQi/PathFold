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
#include <stdexcept>

#include "framework/test_common.h"
#include "framework/typed_scalar_results.h"
#include "neug/transaction/embedded_transaction.h"

namespace {
bool oracle(neug::NeugDB& db, const inc_test::IndexSpec& spec) {
  auto& graph = db.graph();
  const auto& schema = db.schema();
  struct Shape { const char *query, *target, *middle, *outer, *right, *left; };
  const Shape shapes[] = {
      {"hetionet_2-01-CbGaD", "Gene", "Compound", nullptr, "BINDS_CbG", nullptr},
      {"hetionet_2-03-CrCtD", "Compound", "Compound", nullptr, "RESEMBLES_CrC", nullptr},
      {"hetionet_3-01-CbGbCtD", "Compound", "Gene", "Compound", "BINDS_CbG", "BINDS_CbG"},
      {"hetionet_3-02-CbGeAlD", "Anatomy", "Gene", "Compound", "EXPRESSES_AeG", "BINDS_CbG"},
      {"hetionet_3-03-CbGiGaD", "Gene", "Gene", "Compound", "INTERACTS_GiG", "BINDS_CbG"},
      {"hetionet_3-09-CrCrCtD", "Compound", "Compound", "Compound", "RESEMBLES_CrC", "RESEMBLES_CrC"},
      {"hetionet_3-10-CrCbGaD", "Gene", "Compound", "Compound", "BINDS_CbG", "RESEMBLES_CrC"}};
  const Shape* shape = nullptr;
  for (const auto& candidate : shapes)
    if (spec.name == candidate.query) shape = &candidate;
  if (!shape) throw std::runtime_error("Missing oracle shape");
  const auto target = schema.get_vertex_label_id(shape->target);
  const auto middle = schema.get_vertex_label_id(shape->middle);
  const auto outer = shape->outer ? schema.get_vertex_label_id(shape->outer) : middle;
  const auto right = schema.get_edge_label_id(shape->right);
  const auto left = shape->left ? schema.get_edge_label_id(shape->left) : right;
  const auto& fill = spec.edge_groups.front().fill_targets.front();
  const auto name = fill.substr(fill.find('(') + 1, fill.size() - fill.find('(') - 2);
  const auto column = graph.GetVertexPropertyColumn(target,
      schema.get_vertex_schema(target)->get_property_index(name));
  size_t mismatches = 0;
  graph.GetVertexSet(target, 0).foreach_vertex([&](neug::vid_t vertex) {
    int64_t expected = 0;
    auto visit = [&](neug::label_t from, neug::label_t to, neug::label_t edge,
                     neug::vid_t source, auto&& callback) {
      if (schema.has_edge_label(from, to, edge))
        for (auto neighbor : graph.GetGenericOutgoingGraphView(from, to, edge, 0).get_edges(source)) callback(neighbor);
      if (schema.has_edge_label(to, from, edge))
        for (auto neighbor : graph.GetGenericIncomingGraphView(from, to, edge, 0).get_edges(source)) callback(neighbor);
    };
    // Independently enumerate every two-edge walk; do not factor degrees.
    // Preserve parallel edges, return walks and both self-loop orientations.
    visit(target, middle, right, vertex, [&](neug::vid_t m) {
      if (shape->left) visit(middle, outer, left, m, [&](neug::vid_t) { ++expected; });
      else ++expected;
    });
    if (column->get_prop(vertex).as_int64() != expected) {
      ++mismatches;
      std::cerr << "HETIONET_ORACLE vertex=" << vertex << " expected=" << expected
                << " actual=" << column->get_prop(vertex).as_int64() << '\n';
    }
  });
  std::cout << "HETIONET_ORACLE index=" << spec.name << " mismatches=" << mismatches << '\n';
  return mismatches == 0;
}
}

int main(int argc, char** argv) {
  if (argc != 2 || std::filesystem::exists(argv[1])) return 2;
  try {
    auto require = [](bool ok, const char* message) {
      if (!ok) throw std::runtime_error(message);
    };
    neug::NeugDB db;
    require(db.Open(argv[1], 4, neug::DBMode::READ_WRITE, "gopt", false, true, false, false), "open");
    auto connection = db.Connect();
    for (const auto* query : {
        "CREATE NODE TABLE Compound(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Gene(id INT64 PRIMARY KEY)",
        "CREATE NODE TABLE Anatomy(id INT64 PRIMARY KEY)",
        "CREATE REL TABLE BINDS_CbG(FROM Compound TO Gene)",
        "CREATE REL TABLE EXPRESSES_AeG(FROM Anatomy TO Gene)",
        "CREATE REL TABLE INTERACTS_GiG(FROM Gene TO Gene)",
        "CREATE REL TABLE RESEMBLES_CrC(FROM Compound TO Compound)",
        "CREATE(:Compound{id:1}),(:Compound{id:2}),(:Compound{id:3}),(:Gene{id:1}),(:Gene{id:2}),(:Anatomy{id:1}),(:Anatomy{id:2}),(:Anatomy{id:3})",
        "MATCH(c:Compound{id:1}),(g:Gene{id:1}) CREATE(c)-[:BINDS_CbG]->(g),(c)-[:BINDS_CbG]->(g)",
        "MATCH(c:Compound{id:2}),(g:Gene) CREATE(c)-[:BINDS_CbG]->(g)",
        "MATCH(a:Anatomy{id:1}),(g:Gene{id:1}) CREATE(a)-[:EXPRESSES_AeG]->(g),(a)-[:EXPRESSES_AeG]->(g)",
        "MATCH(a:Anatomy{id:2}),(g:Gene) CREATE(a)-[:EXPRESSES_AeG]->(g)",
        "MATCH(g1:Gene{id:1}),(g2:Gene{id:2}) CREATE(g1)-[:INTERACTS_GiG]->(g2),(g1)-[:INTERACTS_GiG]->(g2),(g2)-[:INTERACTS_GiG]->(g1),(g1)-[:INTERACTS_GiG]->(g1)",
        "MATCH(c1:Compound{id:1}),(c2:Compound{id:2}) CREATE(c1)-[:RESEMBLES_CrC]->(c2),(c1)-[:RESEMBLES_CrC]->(c2),(c2)-[:RESEMBLES_CrC]->(c1),(c1)-[:RESEMBLES_CrC]->(c1)"})
      require(inc_test::execute(*connection, query), query);
    // Check the walk interpretation against unindexed row enumeration,
    // independently of both FILL and the aggregate executor.
    auto walks = connection->Query("MATCH(c1:Compound)-[:BINDS_CbG]-(g:Gene)-[:BINDS_CbG]-(c2:Compound) RETURN c2.id", "read");
    require(bool(walks), "unindexed walks");
    std::vector<int64_t> counts(4, 0);
    for (size_t row = 0; row < walks->length(); ++row)
      ++counts.at(std::stoll(neug::test::exact_row_values(*walks, row).at(0)));
    require(counts == std::vector<int64_t>{0, 6, 4, 0}, "unindexed walk semantics");
    // Exercise sparse VID-domain lookups as well as the compact Compound and
    // Anatomy domains, without adding any paths to the independent oracle.
    neug::Allocator vertexAllocator(neug::MemoryStrategy::kMemoryOnly, "");
    {
      neug::EmbeddedTransaction transaction(db.graph(), vertexAllocator, nullptr,
                                             &db.getFillIndexRegistry());
      const auto gene = db.schema().get_vertex_label_id("Gene");
      for (int64_t id = 10; id <= 5010; ++id) {
        neug::vid_t vertex;
        require(transaction.transaction.AddVertex(
                    gene, neug::Property::from_int64(id), {}, vertex),
                "sparse-domain vertex");
      }
      require(transaction.transaction.Commit(), "sparse-domain commit");
    }
    inc_test::DirectMutator mutator(db);
    for (const auto* name : {"hetionet_2-01-CbGaD", "hetionet_2-03-CrCtD",
                            "hetionet_3-01-CbGbCtD", "hetionet_3-02-CbGeAlD",
                            "hetionet_3-03-CbGiGaD", "hetionet_3-09-CrCrCtD",
                            "hetionet_3-10-CrCbGaD"}) {
      const auto* spec = inc_test::findIndexSpec(name);
      require(spec != nullptr, "index spec");
      for (auto group : spec->edge_groups) {
        for (auto& variant : group.variants) variant.delete_by_properties = true;
        for (int percent : {25, 50, 100}) {
          require(inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "setup");
          mutator.refresh();
          require(oracle(db, *spec), "initial oracle");
          bool ok;
          const auto initial = inc_test::snapshot(*connection, *spec, ok);
          require(ok, "initial snapshot");
          const auto sample = inc_test::sampleEdges(db, *connection, group, percent, 42, ok);
          require(ok, "sample");
          const auto base = inc_test::baseEdgeFingerprint(db, group);
          for (int round = 0; round < 2; ++round) {
            db.getFillIndexRegistry().ResetMaintenanceTiming();
            require(inc_test::deleteEdges(mutator, group, sample) && oracle(db, *spec), "delete oracle");
            if (std::string(name).starts_with("hetionet_2-"))
              require(db.getFillIndexRegistry().GetMaintenanceTiming(group.fill_targets.front()).anchored_degree_batches > 0,
                      "expected undirected degree count path");
            else if (!std::getenv("NEUG_DISABLE_FACTORIZED_TWO_HOP_COUNT"))
              require(db.getFillIndexRegistry().GetMaintenanceTiming().factorized_two_hop_batches > 0,
                      "expected factored count path");
            const auto deleted = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::cleanupIndex(db, *connection, spec) && inc_test::setupIndex(*connection, *spec), "rebuild");
            mutator.refresh();
            const auto rebuilt = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::compareSnapshots(deleted, rebuilt, "Hetionet rebuild"), "rebuild comparison");
            require(inc_test::insertEdges(mutator, group, sample) && oracle(db, *spec), "insert oracle");
            const auto restored = inc_test::snapshot(*connection, *spec, ok);
            require(ok && inc_test::compareSnapshots(initial, restored, "Hetionet restored"), "restore comparison");
            require(base == inc_test::baseEdgeFingerprint(db, group), "base fingerprint");
          }
          // Abort a real physical-edge deletion and verify both base storage
          // and the materialized property undo together; then reuse the index.
          const auto& variant = group.variants.front();
          const auto src = db.schema().get_vertex_label_id(variant.source_label);
          const auto dst = db.schema().get_vertex_label_id(variant.destination_label);
          const auto rel = db.schema().get_edge_label_id(variant.edge_label);
          std::vector<std::pair<neug::vid_t, int32_t>> outgoing, incoming;
          const auto view = db.graph().GetGenericOutgoingGraphView(src, dst, rel, 0);
          db.graph().GetVertexSet(src, 0).foreach_vertex([&](neug::vid_t v) {
            if (!outgoing.empty()) return;
            const auto adjacent = view.get_edges(v);
            if (adjacent.begin() != adjacent.end()) {
              const auto edge = adjacent.begin();
              outgoing.emplace_back(v, edge.get_offset());
              incoming.emplace_back(edge.get_vertex(), -1);
            }
          });
          require(!outgoing.empty(), "rollback edge");
          neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
          {
            neug::EmbeddedTransaction transaction(db.graph(), allocator, nullptr, &db.getFillIndexRegistry());
            require(transaction.transaction.BatchDeleteEdges(src, dst, rel, outgoing, incoming).ok(), "rollback delete");
            require(oracle(db, *spec), "oracle inside transaction");
            transaction.transaction.Abort();
          }
          const auto after_abort = inc_test::snapshot(*connection, *spec, ok);
          require(ok && inc_test::compareSnapshots(initial, after_abort, "Hetionet rollback") &&
                      base == inc_test::baseEdgeFingerprint(db, group) && oracle(db, *spec), "rollback restoration");
          require(inc_test::deleteEdges(mutator, group, sample) && oracle(db, *spec) &&
                      inc_test::insertEdges(mutator, group, sample) && oracle(db, *spec), "reuse after abort");
        }
      }
      require(inc_test::cleanupIndex(db, *connection, spec), "cleanup");
    }
    connection->Close();
    connection.reset();
    db.Close();
    std::cout << "HETIONET_COUNT_BOUNDARIES PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "HETIONET_COUNT_BOUNDARIES FAIL " << error.what() << '\n';
    return 1;
  }
}
