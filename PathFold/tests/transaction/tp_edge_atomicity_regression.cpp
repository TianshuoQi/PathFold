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
// Exercise real TP writes, temporal edge payloads, duplicate physical edges,
// incremental COUNT writeback, and rollback without an external database.
#include <unistd.h>

#include <algorithm>
#include <bit>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <iostream>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include "neug/execution/execute/query_cache.h"
#include "neug/execution/common/types/graph_types.h"
#include "neug/main/connection.h"
#include "neug/main/neug_db.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/insert_transaction.h"
#include "neug/transaction/read_transaction.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/wal.h"
#ifdef BUILD_HTTP_SERVER
#include "neug/server/neug_db_session.h"
#endif

namespace {
using neug::Property;

void require(bool condition, const std::string& message) {
  if (!condition)
    throw std::runtime_error(message);
}

class TestWal final : public neug::IWalWriter {
 public:
  std::string type() const override { return "test"; }
  void open() override {}
  void close() override {}
  bool append(const char*, size_t) override { return accept; }
  bool accept = true;
};

class Fixture {
 public:
  explicit Fixture(const std::string& property_definition) {
    auto path = (std::filesystem::temp_directory_path() / "neug-tp-edge-atomicity-XXXXXX").string();
    require(mkdtemp(path.data()) != nullptr, "Cannot create temporary database");
    directory = path;
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.checkpoint_after_recovery = false;
    config.enable_auto_compaction = false;
    require(db.Open(config), "Cannot open temporary database");
    connection = db.Connect();
    execute("CREATE NODE TABLE A(id INT64 PRIMARY KEY)");
    execute(
        "CREATE NODE TABLE B(id INT64 PRIMARY KEY, linkCount INT64 DEFAULT 0)");
    execute("CREATE REL TABLE R(FROM A TO B" + property_definition + ")");
    execute("CREATE (:A {id:1}), (:A {id:2}), (:B {id:1}), (:B {id:2})");
    execute(
        "FILL B(linkCount) FROM (MATCH (a:A)-[:R]->(b:B) RETURN "
        "b.id,count(a))");
    db.RefreshFillRegistry();
    require(!db.getFillIndexRegistry().empty(),
            "COUNT maintainer not registered");
    a = db.schema().get_vertex_label_id("A");
    b = db.schema().get_vertex_label_id("B");
    r = db.schema().get_edge_label_id("R");
    versions.init_ts(0, 1);
    cache =
        std::make_unique<neug::execution::LocalQueryCache>(db.GetQueryCache());
  }

  ~Fixture() {
    connection.reset();
    db.Close();
    std::filesystem::remove_all(directory);
  }

  void execute(const std::string& query) {
    auto result = connection->Query(query);
    require(static_cast<bool>(result),
            query + (result ? "" : ": " + result.error().ToString()));
  }

  void transaction(
      const std::function<void(neug::UpdateTransaction&)>& action,
      bool commit = true,
      neug::FillIndexMaintenanceRegistry* override_registry = nullptr) {
    neug::UpdateTransaction txn(
        db.graph(), allocator, wal, versions, *cache,
        versions.acquire_update_timestamp(),
        override_registry ? override_registry : &db.getFillIndexRegistry());
    action(txn);
    if (commit)
      require(txn.Commit(), "Commit failed");
    else
      txn.Abort();
  }

  void check(size_t expected,
             const std::vector<Property>* expected_properties = nullptr) {
    neug::ReadTransaction txn(db.graph(), versions,
                              versions.acquire_read_timestamp());
    const auto outgoing =
        db.graph()
            .GetGenericOutgoingGraphView(a, b, r, txn.timestamp())
            .get_edges(0);
    const auto incoming =
        db.graph()
            .GetGenericIncomingGraphView(b, a, r, txn.timestamp())
            .get_edges(0);
    size_t out_count = 0;
    size_t in_count = 0;
    auto inspect = [&](const neug::NbrList& edges, size_t& count) {
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        require(it.get_vertex() == 0, "Unexpected edge endpoint");
        ++count;
        if (expected_properties) {
          for (size_t col = 0; col < expected_properties->size(); ++col) {
            require(
                db.graph().GetEdgeDataAccessor(a, b, r, col).get_data(it) ==
                    (*expected_properties)[col],
                "Payload differs between expected value and a CSR direction");
          }
        }
      }
    };
    inspect(outgoing, out_count);
    inspect(incoming, in_count);
    // Generic refresh/AP paths must preserve the same physical edge pairing
    // as TP writes, including parallel unbundled rows after update/abort.
    const auto out_view = db.graph().GetGenericOutgoingGraphView(a, b, r, txn.timestamp());
    const auto in_view = db.graph().GetGenericIncomingGraphView(b, a, r, txn.timestamp());
    const auto types = db.schema().get_edge_properties(a, b, r);
    std::vector<int32_t> reverse_offsets;
    for (auto edge = outgoing.begin(); edge != outgoing.end(); ++edge) {
      neug::execution::EdgeRecord record;
      record.src = 0;
      record.dst = edge.get_vertex();
      record.dir = neug::execution::Direction::kOut;
      record.prop = edge.get_data_ptr();
      const auto offsets = neug::record_to_csr_offset_pair(out_view, in_view, record, types);
      require(offsets.first == edge.get_offset(), "Generic pairing changed outgoing identity");
      require(std::find(reverse_offsets.begin(), reverse_offsets.end(), offsets.second) == reverse_offsets.end(),
              "Generic pairing reused a parallel incoming edge");
      reverse_offsets.push_back(offsets.second);
      require(neug::search_other_offset_with_cur_offset(in_view, out_view,
                  edge.get_vertex(), 0, offsets.second, types) == offsets.first,
              "Generic reverse pairing changed physical identity");
    }
    require(out_count == expected && in_count == expected,
            "CSR counts differ: expected=" + std::to_string(expected) +
                " outgoing=" + std::to_string(out_count) +
                " incoming=" + std::to_string(in_count));
    if (db.graph().IsValidLid(b, 0, txn.timestamp())) {
      const auto actual =
          db.graph().GetVertexPropertyColumn(b, "linkCount")->get(0).as_int64();
      require(actual == static_cast<int64_t>(expected),
              "Maintained COUNT differs: expected=" + std::to_string(expected) +
                  " actual=" + std::to_string(actual));
    }
  }

  std::string directory;
  neug::NeugDB db;
  std::shared_ptr<neug::Connection> connection;
  neug::TPVersionManager versions;
  neug::Allocator allocator{neug::MemoryStrategy::kMemoryOnly, ""};
  TestWal wal;
  std::unique_ptr<neug::execution::LocalQueryCache> cache;
  neug::label_t a{}, b{}, r{};
};

void temporal_properties_equal() {
  const std::vector<Property> values{
      Property::from_date(neug::Date("2012-11-29")),
      Property::from_datetime(neug::DateTime("2012-11-29T02:52:48.144+00:00")),
      Property::from_interval(neug::Interval(std::string("1 day 2 hours")))};
  const std::vector<Property> different{
      Property::from_date(neug::Date("2012-11-30")),
      Property::from_datetime(neug::DateTime("2012-11-29T02:52:48.145+00:00")),
      Property::from_interval(neug::Interval(std::string("1 day 3 hours")))};
  for (size_t i = 0; i < values.size(); ++i) {
    require(values[i] == values[i], "Temporal property not equal to itself");
    auto copy = values[i];
    require(values[i] == copy, "Equal temporal payloads compare unequal");
    require(!(values[i] == different[i]),
            "Different temporal payloads compare equal");
  }
  require(!(values[0] == values[1]), "Different temporal types compare equal");
}

void temporal_transactions(const std::string& name,
                           const std::string& definition,
                           const std::vector<Property>& properties,
                           const Property& changed) {
  Fixture f(definition);
  const auto add = [&](neug::UpdateTransaction& txn) {
    require(txn.AddEdge(f.a, 0, f.b, 0, f.r, properties), "AddEdge failed");
  };
  // Leave dead physical slots before inserting duplicate visible edges.
  f.transaction(add, false);
  f.check(0);
  f.transaction([&](auto& txn) {
    add(txn);
    add(txn);
  });
  f.check(2, &properties);
  f.transaction(
      [&](auto& txn) {
        require(txn.UpdateEdgeProperty(f.a, 0, f.b, 0, f.r, 0, changed),
                "Temporal edge update failed");
      },
      false);
  f.check(2, &properties);
  f.transaction(
      [&](auto& txn) {
        require(txn.BatchDeleteEdges(f.a, f.b, f.r, {{0, 0}, {0, 0}}).ok(),
                "Duplicate batch deletion failed");
      },
      false);
  f.check(2, &properties);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r), "DeleteEdges failed");
  });
  f.check(0);
  f.transaction([&](auto& txn) {
    const std::vector<
        std::tuple<neug::vid_t, neug::vid_t, std::vector<Property>>>
        batch{{0, 0, properties}, {0, 0, properties}, {0, 0, properties}};
    require(txn.BatchAddEdges(f.a, f.b, f.r, batch).ok(),
            "BatchAddEdges failed");
  });
  f.check(3, &properties);
  f.transaction(
      [&](auto& txn) {
        require(txn.DeleteVertex(f.a, 0), "Source vertex delete failed");
      },
      false);
  f.check(3, &properties);
  f.transaction([&](auto& txn) {
    auto edges = txn.GetGenericOutgoingGraphView(f.a, f.b, f.r).get_edges(0);
    auto edge = edges.begin();
    ++edge;
    require(txn.DeleteEdge(f.a, 0, f.b, 0, f.r, edge.get_offset(), -1),
            "Individual duplicate edge deletion failed");
  });
  f.check(2, &properties);
  f.wal.accept = false;
  bool commit_failed = false;
  try {
    f.transaction(add);
  } catch (const std::exception&) { commit_failed = true; }
  require(commit_failed, "Injected WAL failure did not reject commit");
  f.wal.accept = true;
  f.check(2, &properties);
  f.transaction([&](auto& txn) {
    require(txn.DeleteVertex(f.b, 0), "Destination vertex delete failed");
  });
  f.check(0);
  std::cout << "PASS " << name
            << " commit/update/delete/batch/abort/WAL failure\n";
}

void failed_notification_rolls_back(bool batch, bool property_free) {
  Fixture f(property_free ? "" : ", created TIMESTAMP");
  const std::vector<Property> properties =
      property_free ? std::vector<Property>{}
                    : std::vector<Property>{Property::from_datetime(
                          neug::DateTime(1354157568144))};
  neug::FillIndexMaintenanceRegistry failing_registry;
  bool reached_notification = false;
  failing_registry.SetPopulateCallback([&](auto&) {
    reached_notification = true;
    throw std::runtime_error("Injected maintainer discovery failure");
  });
  bool rejected = false;
  try {
    f.transaction(
        [&](auto& txn) {
          if (!batch) {
            require(txn.AddEdge(f.a, 0, f.b, 0, f.r, properties),
                    "AddEdge failed");
          } else if (property_free) {
            const std::vector<std::pair<neug::vid_t, neug::vid_t>> edges{
                {0, 0}, {0, 0}};
            require(txn.BatchAddEdges(f.a, f.b, f.r, edges).ok(),
                    "Empty batch failed");
          } else {
            const std::vector<
                std::tuple<neug::vid_t, neug::vid_t, std::vector<Property>>>
                edges{{0, 0, properties}, {0, 0, properties}};
            require(txn.BatchAddEdges(f.a, f.b, f.r, edges).ok(),
                    "Property batch failed");
          }
        },
        true, &failing_registry);
  } catch (const std::exception&) { rejected = true; }
  require(rejected && reached_notification,
          "Did not reach injected notification failure");
  f.check(0);
  // A later successful insert must still pair the correct physical CSR slots.
  f.transaction([&](auto& txn) {
    require(txn.AddEdge(f.a, 0, f.b, 0, f.r, properties),
            "Insert after abort failed");
  });
  f.check(1, &properties);
  std::cout << "PASS notification exception rollback batch=" << batch
            << " property_free=" << property_free << '\n';
}

void partial_storage_insertion_rolls_back() {
  Fixture f(", created TIMESTAMP");
  const std::vector<Property> properties{
      Property::from_datetime(neug::DateTime(1354157568144))};
  bool rejected = false;
  // The incoming CSR accepts this endpoint as a neighbor, while the outgoing
  // CSR rejects it as an out-of-range source. Exercise failure between writes.
  f.transaction(
      [&](auto& txn) {
        try {
          f.db.graph()
              .get_edge_table(f.a, f.b, f.r)
              .AddEdgeWithOffsets(std::numeric_limits<neug::vid_t>::max(), 0,
                                  properties, txn.timestamp(), f.allocator,
                                  true);
        } catch (const std::exception&) { rejected = true; }
      },
      false);
  require(rejected, "Out-of-range physical source was accepted");
  f.check(0);
  bool batch_rejected = false;
  try {
    f.transaction([&](auto& txn) {
      const std::vector<
          std::tuple<neug::vid_t, neug::vid_t, std::vector<Property>>>
          batch{{0, 0, properties}, {0, 0, {}}};
      require(txn.BatchAddEdges(f.a, f.b, f.r, batch).ok(), "Batch failed");
    });
  } catch (const std::exception&) { batch_rejected = true; }
  require(batch_rejected,
          "Invalid payload in second batch member was accepted");
  f.check(0);
  std::cout << "PASS partial storage insertion and partial batch rollback\n";
}

void direct_insert_guards_index_sources() {
  Fixture f(", created TIMESTAMP");
  f.execute("CREATE NODE TABLE Unrelated(id INT64 PRIMARY KEY)");
  auto registry = &f.db.getFillIndexRegistry();
  for (bool edge : {false, true}) {
    bool rejected = false;
    try {
      neug::InsertTransaction txn(f.db.graph(), f.allocator, f.wal, f.versions,
                                  f.versions.acquire_insert_timestamp(),
                                  registry);
      if (edge) {
        require(txn.AddEdge(
                    f.a, 0, f.b, 0, f.r,
                    {Property::from_datetime(neug::DateTime(1354157568144))}),
                "Insert-only AddEdge unexpectedly returned false");
      } else {
        neug::vid_t inserted;
        require(txn.AddVertex(f.a, Property::from_int64(9), {}, inserted),
                "Insert-only AddVertex unexpectedly returned false");
      }
    } catch (const std::exception& error) {
      rejected = std::string(error.what()).find("UpdateTransaction") !=
                 std::string::npos;
    }
    require(rejected,
            "Direct insert transaction did not reject an indexed source");
  }
  f.check(0);
  {
    neug::InsertTransaction txn(f.db.graph(), f.allocator, f.wal, f.versions,
                                f.versions.acquire_insert_timestamp(),
                                registry);
    neug::vid_t inserted;
    require(txn.AddVertex(f.db.schema().get_vertex_label_id("Unrelated"),
                          Property::from_int64(9), {}, inserted),
            "Unrelated vertex should remain insertable");
    require(txn.Commit(), "Unrelated insert transaction failed");
  }
  std::cout << "PASS direct InsertTransaction source guards\n";
}

void zero_hop_vertex_lifecycle() {
  Fixture f(", created TIMESTAMP");
  f.execute(
      "CREATE NODE TABLE P(id INT64 PRIMARY KEY, descendantCount INT64 DEFAULT "
      "0)");
  f.execute("CREATE NODE TABLE C(id INT64 PRIMARY KEY)");
  f.execute("CREATE REL TABLE NEXT(FROM C TO P, FROM C TO C)");
  f.execute("CREATE REL TABLE Reach(FROM C TO P, FROM P TO P)");
  f.execute("CREATE (:P {id:1}),(:C {id:1}),(:C {id:2})");
  f.execute(
      "FILL Reach() FROM (MATCH (root:P)<-[:NEXT*0..]-(child:C:P) RETURN "
      "child.id,root.id)");
  f.execute(
      "FILL P(descendantCount) FROM (MATCH(child:C)-[:Reach]->(root:P) RETURN "
      "root.id,count(child))");
  f.db.RefreshFillRegistry();
  const auto p = f.db.schema().get_vertex_label_id("P");
  const auto c = f.db.schema().get_vertex_label_id("C");
  const auto next = f.db.schema().get_edge_label_id("NEXT");
  const auto reach = f.db.schema().get_edge_label_id("Reach");
  size_t check_number = 0;
  const auto check_reach = [&](size_t roots, size_t children) {
    ++check_number;
    neug::ReadTransaction txn(f.db.graph(), f.versions,
                              f.versions.acquire_read_timestamp());
    for (const auto& [label, expected] :
         {std::pair{p, roots}, std::pair{c, children}}) {
      size_t actual = 0;
      const auto outgoing = f.db.graph().GetGenericOutgoingGraphView(
          label, p, reach, txn.timestamp());
      auto vertices = f.db.graph().GetVertexSet(label, txn.timestamp());
      vertices.foreach_vertex([&](neug::vid_t src) {
        const auto edges = outgoing.get_edges(src);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
          ++actual;
          if (label == p)
            require(edge.get_vertex() == src,
                    "Zero-hop root is not a self edge");
        }
      });
      require(actual == expected,
              "Zero-hop Reach count differs at check " +
                  std::to_string(check_number) + " for label " +
                  f.db.schema().get_vertex_label_name(label) + ": expected=" +
                  std::to_string(expected) + " actual=" +
                  std::to_string(actual));
    }
    // This fixture has only direct NEXT-to-P links, so counting source NEXT
    // edges gives an independent oracle for the downstream Reach aggregate.
    const auto roots_view = f.db.graph().GetVertexSet(p, txn.timestamp());
    const auto parents =
        f.db.graph().GetGenericIncomingGraphView(p, c, next, txn.timestamp());
    const auto counts =
        f.db.graph().GetVertexPropertyColumn(p, "descendantCount");
    roots_view.foreach_vertex([&](neug::vid_t root) {
      int64_t expected = 0;
      const auto incoming = parents.get_edges(root);
      for (auto edge = incoming.begin(); edge != incoming.end(); ++edge)
        ++expected;
      require(counts->get(root).as_int64() == expected,
              "Downstream Reach COUNT differs from source NEXT oracle");
    });
  };
  check_reach(1, 0);
  neug::vid_t root;
  f.transaction([&](auto& txn) {
    require(
        txn.AddVertex(p, Property::from_int64(2),
                      txn.schema().get_vertex_default_property_values(p), root),
        "Root insert failed");
  });
  check_reach(2, 0);
  f.transaction([&](auto& txn) {
    require(txn.AddEdge(c, 0, p, root, next, {}), "Child link insert failed");
  });
  check_reach(2, 1);
  // Reach is maintained for a child with several parents, so a second parent
  // is accepted. Both insertions must be undone when the transaction aborts,
  // including the Reach shortcut and its dependent COUNT writeback.
  f.transaction(
      [&](auto& txn) {
        require(txn.AddEdge(c, 1, p, 0, next, {}),
                "First parent insertion failed");
        require(txn.AddEdge(c, 0, p, 0, next, {}),
                "Second parent insertion failed");
      },
      false);
  check_reach(2, 1);
  {
    neug::ReadTransaction txn(f.db.graph(), f.versions,
                              f.versions.acquire_read_timestamp());
    const auto outgoing =
        f.db.graph().GetGenericOutgoingGraphView(c, p, next, txn.timestamp());
    auto original = outgoing.get_edges(0);
    require(original.begin() != original.end() &&
                original.begin().get_vertex() == root,
            "Second-parent abort removed the original source edge");
    auto edge = original.begin();
    ++edge;
    require(edge == original.end(),
            "Second-parent abort left an extra source edge");
    const auto previous_success = outgoing.get_edges(1);
    require(
        previous_success.begin() == previous_success.end(),
        "Second-parent abort failed to undo the earlier successful mutation");
  }
  f.transaction(
      [&](auto& txn) {
        require(txn.DeleteVertex(p, root), "Root delete failed");
      },
      false);
  check_reach(2, 1);
  f.transaction([&](auto& txn) {
    require(txn.DeleteVertex(p, root), "Root delete failed");
  });
  check_reach(1, 0);
  f.transaction(
      [&](auto& txn) {
        neug::vid_t temporary;
        require(
            txn.AddVertex(p, Property::from_int64(3),
                          txn.schema().get_vertex_default_property_values(p),
                          temporary),
            "Temporary root insert failed");
      },
      false);
  check_reach(1, 0);
  std::cout << "PASS generic zero-hop lifecycle and second-parent rollback "
               "across source/Reach/COUNT\n";
}

uint64_t floating_bits(const Property& value) {
  return value.type() == neug::DataTypeId::kFloat
             ? std::bit_cast<uint32_t>(value.as_float())
             : std::bit_cast<uint64_t>(value.as_double());
}

void floating_payload_identity(const std::string& type,
                               const std::vector<Property>& values) {
  Fixture f(", payload " + type);
  require(!(values[0] == values[0]), "Global Property NaN equality changed");
  const auto payloads = [&](const std::vector<Property>& expected) {
    f.check(expected.size());
    std::vector<uint64_t> wanted;
    for (const auto& property : expected)
      wanted.push_back(floating_bits(property));
    std::sort(wanted.begin(), wanted.end());
    neug::ReadTransaction txn(f.db.graph(), f.versions,
                              f.versions.acquire_read_timestamp());
    const auto outgoing =
        f.db.graph()
            .GetGenericOutgoingGraphView(f.a, f.b, f.r, txn.timestamp())
            .get_edges(0);
    const auto incoming =
        f.db.graph()
            .GetGenericIncomingGraphView(f.b, f.a, f.r, txn.timestamp())
            .get_edges(0);
    for (const auto* edges : {&outgoing, &incoming}) {
      std::vector<uint64_t> actual;
      const auto accessor = f.db.graph().GetEdgeDataAccessor(f.a, f.b, f.r, 0);
      for (auto edge = edges->begin(); edge != edges->end(); ++edge)
        actual.push_back(floating_bits(accessor.get_data(edge)));
      std::sort(actual.begin(), actual.end());
      require(actual == wanted,
              "Floating payload bits differ across CSR directions");
    }
  };
  f.transaction([&](auto& txn) {
    for (const auto& value : values)
      require(txn.AddEdge(f.a, 0, f.b, 0, f.r, {value}),
              "Floating edge insertion failed");
  });
  payloads(values);
  const auto nan2_offset = [&](auto& txn) {
    const auto edges =
        txn.GetGenericOutgoingGraphView(f.a, f.b, f.r).get_edges(0);
    const auto accessor = f.db.graph().GetEdgeDataAccessor(f.a, f.b, f.r, 0);
    for (auto edge = edges.begin(); edge != edges.end(); ++edge)
      if (floating_bits(accessor.get_data(edge)) == floating_bits(values[1]))
        return edge.get_offset();
    throw std::runtime_error("Second NaN payload not found");
  };
  f.transaction(
      [&](auto& txn) {
        const auto finite = values[0].type() == neug::DataTypeId::kFloat
                                ? Property::from_float(7)
                                : Property::from_double(7);
        require(txn.UpdateEdgeProperty(f.a, 0, f.b, 0, f.r, nan2_offset(txn),
                                       -1, 0, finite),
                "NaN edge update failed");
      },
      false);
  payloads(values);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdge(f.a, 0, f.b, 0, f.r, nan2_offset(txn), -1),
            "Specific NaN payload deletion failed");
  });
  auto remaining = values;
  remaining.erase(remaining.begin() + 1);
  payloads(remaining);
  f.transaction(
      [&](auto& txn) {
        require(txn.BatchDeleteEdges(f.a, f.b, f.r, {{0, 0}, {0, 0}}).ok(),
                "Duplicate NaN batch deletion failed");
      },
      false);
  payloads(remaining);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r),
            "Floating payload DeleteEdges failed");
  });
  payloads({});
  std::cout << "PASS " << type
            << " NaN payload identity, duplicate rank, signed zero and abort\n";
}

void workload_sum_keeps_typed_ast_and_transaction_retractions() {
  Fixture f(", witnesses INT64 DEFAULT 0, posts INT64 DEFAULT 0");
  f.execute("CREATE NODE TABLE C(id INT64 PRIMARY KEY)");
  f.execute("CREATE NODE TABLE D(id INT64 PRIMARY KEY)");
  f.execute("CREATE REL TABLE E(FROM A TO C, FROM A TO D)");
  f.execute("CREATE (:C{id:1}),(:D{id:1}),(:D{id:2})");
  f.execute("MATCH(a:A{id:1}),(b:B{id:1}),(c:C{id:1}),(d:D{id:1}) "
            "CREATE(a)-[:R]->(b),(a)-[:E]->(c),(a)-[:E]->(c),(a)-[:E]->(d)");
  f.execute("FILL R(witnesses,posts) FROM (MATCH(a:A)-[:R]->(b:B) WITH a,b "
            "MATCH(a)-[:E]->(x:C:D) RETURN a.id,b.id,COUNT(*),"
            "SUM(CASE WHEN label(x)='D' THEN 1 ELSE 0 END))");
  const auto c = f.db.schema().get_vertex_label_id("C");
  const auto d = f.db.schema().get_vertex_label_id("D");
  const auto e = f.db.schema().get_edge_label_id("E");
  const auto check = [&](int64_t witnesses, int64_t posts) {
    for (const auto& view : {
             f.db.graph().GetGenericOutgoingGraphView(f.a, f.b, f.r, neug::MAX_TIMESTAMP),
             f.db.graph().GetGenericIncomingGraphView(f.b, f.a, f.r, neug::MAX_TIMESTAMP)}) {
      const auto edges = view.get_edges(0);
      auto edge = edges.begin();
      require(edge != edges.end(), "SUM carrier disappeared");
      require(f.db.graph().GetEdgeDataAccessor(f.a, f.b, f.r, 0).get_data(edge).as_int64() == witnesses,
              "Workload COUNT differs after transaction");
      require(f.db.graph().GetEdgeDataAccessor(f.a, f.b, f.r, 1).get_data(edge).as_int64() == posts,
              "Workload typed CASE SUM differs after transaction");
    }
  };
  check(3, 1);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, c, 0, e), "SUM source deletion failed");
    check(1, 1);
  }, false);
  check(3, 1);
  f.transaction([&](auto& txn) {
    require(txn.AddEdge(f.a, 0, d, 1, e, {}), "SUM source insertion failed");
  });
  check(4, 2);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, d, 0, e), "SUM positive contribution deletion failed");
  });
  check(3, 1);
  // Reopening must reconstruct the same typed AST from the persisted catalog.
  f.cache.reset();
  f.connection.reset();
  f.db.CreateFinalCheckpoint();
  f.db.Close();
  neug::NeugDBConfig config(f.directory, 1);
  config.checkpoint_on_close = config.compact_on_close = config.enable_auto_compaction = false;
  require(f.db.Open(config), "Cannot reopen SUM fixture");
  f.connection = f.db.Connect();
  check(3, 1);
  std::cout << "PASS workload SUM typed CASE, parallel witnesses, commit, abort and reopen\n";
}

void sum_presence_keeps_zero_absence_and_parallel_witnesses() {
  Fixture f("");
  f.execute("ALTER TABLE A ADD score INT64 DEFAULT 0");
  f.execute("ALTER TABLE B ADD total INT64 DEFAULT 0");
  f.execute("ALTER TABLE B ADD present BOOL DEFAULT false");
  f.execute("MATCH(a:A) SET a.score=CASE WHEN a.id=1 THEN 1 ELSE -2 END");
  f.execute("MATCH(a:A{id:1}),(b:B{id:1}) "
            "CREATE(a)-[:R]->(b),(a)-[:R]->(b)");
  f.execute("MATCH(a:A{id:2}),(b:B{id:1}) CREATE(a)-[:R]->(b)");
  f.execute("FILL B(total,present) FROM (MATCH(a:A)-[:R]->(b:B) "
            "RETURN b.id,SUM(a.score),true)");
  f.db.RefreshFillRegistry();
  const auto check = [&](int64_t total, bool present) {
    const auto values = f.db.graph().GetVertexPropertyColumn(f.b, "total");
    const auto presence = f.db.graph().GetVertexPropertyColumn(f.b, "present");
    require(values->get(0).as_int64() == total, "SUM presence total differs");
    require(presence->get(0).as_bool() == present, "SUM group presence differs");
    require(values->get(1).as_int64() == 0 && !presence->get(1).as_bool(),
            "Absent SUM carrier must retain its value/presence defaults");
  };
  check(0, true);  // Two parallel +1 witnesses and one -2 witness.
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r), "SUM positive deletion failed");
  }, false);
  check(0, true);
  f.transaction([&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r), "SUM positive deletion failed");
  });
  check(-2, true);
  f.transaction([&](auto& txn) {
    require(txn.AddEdge(f.a, 0, f.b, 0, f.r, {}) &&
                txn.AddEdge(f.a, 0, f.b, 0, f.r, {}),
            "SUM parallel reinsertion failed");
  });
  check(0, true);
  const auto removeGroup = [&](auto& txn) {
    require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r) &&
                txn.DeleteEdges(f.a, 1, f.b, 0, f.r),
            "SUM group deletion failed");
  };
  f.transaction(removeGroup, false);
  check(0, true);
  f.transaction(removeGroup);
  check(0, false);
  f.transaction([&](auto& txn) {
    require(txn.AddEdge(f.a, 1, f.b, 0, f.r, {}), "SUM absent-group insertion failed");
  });
  check(-2, true);
  const auto score = f.db.schema().get_vertex_schema(f.a)->get_property_index("score");
  f.transaction([&](auto& txn) {
    require(txn.UpdateVertexProperty(f.a, 1, score, Property::from_int64(3)),
            "SUM source property update failed");
  }, false);
  check(-2, true);
  f.transaction([&](auto& txn) {
    require(txn.UpdateVertexProperty(f.a, 1, score, Property::from_int64(3)),
            "SUM source property update failed");
  });
  check(3, true);
  f.cache.reset();
  f.connection.reset();
  f.db.CreateFinalCheckpoint();
  f.db.Close();
  neug::NeugDBConfig config(f.directory, 1);
  config.checkpoint_on_close = config.compact_on_close = config.enable_auto_compaction = false;
  require(f.db.Open(config), "Cannot reopen SUM presence fixture");
  f.connection = f.db.Connect();
  check(3, true);
  std::cout << "PASS SUM presence: zero, absence, parallel bag, delete/reinsert, commit/abort and reopen\n";
}

void abort_restores_snapshot_timestamps(bool unbundled) {
  Fixture f(unbundled ? ", weight INT64, auxiliary INT64" : ", weight INT64");
  const auto properties = unbundled ? "{weight:5,auxiliary:9}" : "{weight:5}";
  f.execute("MATCH(a:A{id:1}),(b:B{id:1}) CREATE(a)-[:R" +
            std::string(properties) + "]->(b),(a)-[:R" + properties + "]->(b)");
  const auto timestamps = [&] {
    std::pair<std::vector<neug::timestamp_t>, std::vector<neug::timestamp_t>> result;
    for (const auto& [view, values] : {
             std::pair{f.db.graph().GetGenericOutgoingGraphView(f.a, f.b, f.r, neug::MAX_TIMESTAMP), &result.first},
             std::pair{f.db.graph().GetGenericIncomingGraphView(f.b, f.a, f.r, neug::MAX_TIMESTAMP), &result.second}})
      for (auto edge = view.get_edges(0).begin(); edge != view.get_edges(0).end(); ++edge)
        values->push_back(edge.get_timestamp());
    return result;
  };
  const auto visible = [&](neug::timestamp_t snapshot) {
    require(f.db.graph().IsValidLid(f.a, 0, snapshot) &&
                f.db.graph().IsValidLid(f.b, 0, snapshot),
            "Abort made an original vertex invisible to its earlier snapshot");
    for (const auto& view : {
             f.db.graph().GetGenericOutgoingGraphView(f.a, f.b, f.r, snapshot),
             f.db.graph().GetGenericIncomingGraphView(f.b, f.a, f.r, snapshot)})
      require(neug::count_visible_neighbors(view.get_edges(0)) == 2,
              "Abort made an original edge invisible to its earlier snapshot");
  };
  const auto embedded = [&] {
    auto result = f.connection->Query("MATCH(a:A)-[e:R]->(b:B) RETURN COUNT(e)", "read");
    require(static_cast<bool>(result), "Embedded read after TP abort failed");
    require(result.value().response().arrays(0).int64_array().values(0) == 2,
            "Embedded read after TP abort lost restored source edges");
  };
  const auto before = timestamps();
  for (const auto operation : {"property", "pair", "single", "batch", "vertex"}) {
    f.transaction([&](auto& txn) {
      const std::string name = operation;
      if (name == "property")
        require(txn.UpdateEdgeProperty(f.a, 0, f.b, 0, f.r, 0, Property::from_int64(7)),
                "Snapshot property update failed");
      else if (name == "pair")
        require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r), "Snapshot pair deletion failed");
      else if (name == "single")
        require(txn.DeleteEdge(f.a, 0, f.b, 0, f.r, 0, -1), "Snapshot edge deletion failed");
      else if (name == "batch")
        require(txn.BatchDeleteEdges(f.a, f.b, f.r, {{0,0},{0,0}}).ok(),
                "Snapshot batch deletion failed");
      else
        require(txn.DeleteVertex(f.b, 0), "Snapshot vertex deletion failed");
    }, false);
    require(timestamps() == before, "Abort did not restore both CSR timestamp preimages");
    visible(0);
    embedded();
    f.check(2);
  }
  // A previous committed TP write has a nonzero timestamp. Unbundled
  // property updates intentionally leave the reverse CSR timestamp older.
  f.transaction([&](auto& txn) {
    require(txn.UpdateEdgeProperty(f.a, 0, f.b, 0, f.r, 0, Property::from_int64(7)),
            "Nonzero snapshot setup failed");
  });
  const auto nonzero = timestamps();
  require(nonzero.first.front() > 0, "Expected a nonzero committed edge timestamp");
  if (unbundled)
    require(nonzero.first != nonzero.second, "Expected independent unbundled CSR timestamps");
  for (const auto update : {false, true}) {
    f.transaction([&](auto& txn) {
      if (update)
        require(txn.UpdateEdgeProperty(f.a, 0, f.b, 0, f.r, 0, Property::from_int64(8)),
                "Nonzero snapshot update failed");
      else
        require(txn.DeleteEdges(f.a, 0, f.b, 0, f.r), "Nonzero snapshot deletion failed");
    }, false);
    require(timestamps() == nonzero, "Abort replaced nonzero/directional timestamp preimages");
    visible(nonzero.first.front());
    f.check(2);
  }
  neug::vid_t inserted;
  f.transaction([&](auto& txn) {
    require(txn.AddVertex(f.a, Property::from_int64(9), {}, inserted),
            "Nonzero vertex snapshot setup failed");
  });
  const auto vertex_timestamp = f.db.graph().get_vertex_table(f.a)
                                    .get_vertex_timestamp().GetTimestamp(inserted);
  require(vertex_timestamp > 0, "Expected a nonzero committed vertex timestamp");
  f.transaction([&](auto& txn) {
    require(txn.DeleteVertex(f.a, inserted), "Nonzero vertex deletion failed");
  }, false);
  require(f.db.graph().get_vertex_table(f.a).get_vertex_timestamp().GetTimestamp(inserted) ==
              vertex_timestamp,
          "Abort replaced the nonzero vertex timestamp preimage");
  require(!f.db.graph().IsValidLid(f.a, inserted, 0) &&
              f.db.graph().IsValidLid(f.a, inserted, vertex_timestamp),
          "Abort changed original vertex snapshot visibility");
  // A final checkpoint deliberately skips compaction and removes the WAL.
  // All surviving edges must therefore reopen at the new timestamp-zero epoch.
  f.cache.reset();
  f.connection.reset();
  f.db.CreateFinalCheckpoint();
  f.db.Close();
  neug::NeugDBConfig config(f.directory, 1);
  config.checkpoint_on_close = config.compact_on_close = config.enable_auto_compaction = false;
  require(f.db.Open(config), "Cannot reopen snapshot fixture");
  f.connection = f.db.Connect();
  visible(0);
  embedded();
  const auto checkpointed = timestamps();
  require(checkpointed == std::make_pair(std::vector<neug::timestamp_t>{0, 0},
                                        std::vector<neug::timestamp_t>{0, 0}),
          "Checkpoint failed to normalize both CSR timestamp epochs");
  require(f.db.graph().IsValidLid(f.a, inserted, 0),
          "Checkpoint failed to normalize the vertex timestamp epoch");
  std::cout << "PASS " << (unbundled ? "unbundled" : "bundled")
            << " abort timestamp preimages, older snapshots, TP-to-embedded reads, checkpoint\n";
}

#ifdef BUILD_HTTP_SERVER
void service_insert_mode_maintains_indexes() {
  Fixture f(", created TIMESTAMP");
  auto versions =
      std::shared_ptr<neug::IVersionManager>(&f.versions, [](auto*) {});
  neug::NeugDBSession session(
      f.db.graph(), f.db.GetPlanner(), f.db.GetQueryCache(), versions,
      f.allocator, f.wal, f.db.config(), 0, &f.db.getFillIndexRegistry());
  auto result = session.Eval(
      R"JSON({"query":"CREATE (a:A {id:9})-[:R {created:TIMESTAMP('2012-11-29 00:00:00')}]->(b:B {id:9})","access_mode":"insert","parameters":{}})JSON");
  require(static_cast<bool>(result),
          "Insert-mode session failed: " +
              (result ? "" : result.error().ToString()));
  {
    auto txn = session.GetReadTransaction();
    neug::vid_t a, b;
    require(f.db.graph().get_lid(f.a, Property::from_int64(9), a,
                                 txn.timestamp()) &&
                f.db.graph().get_lid(f.b, Property::from_int64(9), b,
                                     txn.timestamp()),
            "Insert-mode session did not create vertices");
    const auto edges =
        f.db.graph()
            .GetGenericOutgoingGraphView(f.a, f.b, f.r, txn.timestamp())
            .get_edges(a);
    require(edges.begin() != edges.end() && edges.begin().get_vertex() == b,
            "Insert-mode session did not create the source edge");
    require(f.db.graph()
                    .GetVertexPropertyColumn(f.b, "linkCount")
                    ->get(b)
                    .as_int64() == 1,
            "Insert-mode session failed to maintain COUNT");
  }
  // Routing to UpdateTransaction must not relax the caller's access mode.
  auto invalid = session.Eval(
      R"({"query":"MATCH (b:B) SET b.linkCount=42","access_mode":"insert","parameters":{}})");
  require(!invalid, "Insert access mode incorrectly allowed an update query");
  std::cout << "PASS session insert-mode routing and access validation\n";
}
#endif
}  // namespace

int main() {
  try {
    temporal_properties_equal();
    std::cout << "PASS temporal property equality\n";
    temporal_transactions(
        "TIMESTAMP", ", created TIMESTAMP",
        {Property::from_datetime(neug::DateTime(1354157568144))},
        Property::from_datetime(neug::DateTime(1354157568145)));
    temporal_transactions("DATE", ", created DATE",
                          {Property::from_date(neug::Date("2012-11-29"))},
                          Property::from_date(neug::Date("2012-11-30")));
    temporal_transactions(
        "INTERVAL", ", created INTERVAL",
        {Property::from_interval(neug::Interval(std::string("1 day 2 hours")))},
        Property::from_interval(neug::Interval(std::string("1 day 3 hours"))));
    temporal_transactions(
        "unbundled TIMESTAMP", ", created TIMESTAMP, weight INT64",
        {Property::from_datetime(neug::DateTime(1354157568144)),
         Property::from_int64(7)},
        Property::from_datetime(neug::DateTime(1354157568145)));
    failed_notification_rolls_back(false, false);
    failed_notification_rolls_back(true, false);
    failed_notification_rolls_back(true, true);
    partial_storage_insertion_rolls_back();
    direct_insert_guards_index_sources();
    zero_hop_vertex_lifecycle();
    workload_sum_keeps_typed_ast_and_transaction_retractions();
    sum_presence_keeps_zero_absence_and_parallel_witnesses();
    abort_restores_snapshot_timestamps(false);
    abort_restores_snapshot_timestamps(true);
    floating_payload_identity(
        "FLOAT",
        {Property::from_float(std::bit_cast<float>(uint32_t{0x7fc00001})),
         Property::from_float(std::bit_cast<float>(uint32_t{0x7fc00002})),
         Property::from_float(std::bit_cast<float>(uint32_t{0x7fc00001})),
         Property::from_float(0.0f), Property::from_float(-0.0f)});
    floating_payload_identity(
        "DOUBLE", {Property::from_double(
                       std::bit_cast<double>(uint64_t{0x7ff8000000000001})),
                   Property::from_double(
                       std::bit_cast<double>(uint64_t{0x7ff8000000000002})),
                   Property::from_double(
                       std::bit_cast<double>(uint64_t{0x7ff8000000000001})),
                   Property::from_double(0.0), Property::from_double(-0.0)});
#ifdef BUILD_HTTP_SERVER
    service_insert_mode_maintains_indexes();
#endif
    std::cout << "All TP edge atomicity regressions passed\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL " << error.what() << '\n';
    return 1;
  }
}
