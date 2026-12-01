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
// Stored temporal predicates must agree with their initial source query.
#include <gtest/gtest.h>

#include <array>
#include <cstdlib>
#include <filesystem>
#include <functional>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_expr_converter.h"
#include "neug/compiler/common/types/timestamp_t.h"
#include "neug/execution/expression/expr.h"
#include "neug/generated/proto/plan/expr.pb.h"
#include "neug/neug.h"
#include "neug/server/neug_db_service.h"
#include "neug/transaction/update_transaction.h"

namespace {
void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

neug::execution::Value evaluateStoredLiteral(neug::common::Value value) {
  const neug::binder::LiteralExpression literal(std::move(value), "literal");
  auto ast = neug::catalog::ConvertFillIndexExprToAst(
      literal, [](const std::string&) -> std::optional<uint32_t> {
        return std::nullopt;
      });
  // Exercise the same serialized boundary used when a database is reopened.
  ::common::Expression restored;
  require(restored.ParseFromString(ast->SerializeAsString()), "Cannot reload AST");
  neug::execution::ContextMeta meta;
  auto tree = neug::execution::parse_expression(
      restored, meta, neug::execution::VarType::kRecord);
  neug::execution::ParamsMap parameters;
  auto bound = tree->bind(nullptr, parameters);
  neug::execution::Context context;
  return bound->Cast<neug::execution::RecordExprBase>().eval_record(context, 0);
}

TEST(TemporalFillLiteral, FoldedTimestampRetainsItsTypeAndMilliseconds) {
  const std::string text = "2007-03-04 05:06:07.123";
  auto value = evaluateStoredLiteral(neug::common::Value(
      neug::common::Timestamp::fromCString(text.data(), text.size())));
  ASSERT_EQ(value.type().id(), neug::DataTypeId::kTimestampMs);
  ASSERT_FALSE(value.IsNull());
  EXPECT_EQ(value.GetValue<neug::DateTime>().milli_second,
            neug::DateTime(text).milli_second);
}

TEST(TemporalFillLiteral, TypedNullTimestampRemainsNullAfterSerialization) {
  auto value = evaluateStoredLiteral(neug::common::Value::createNullValue(
      neug::common::LogicalType::TIMESTAMP()));
  EXPECT_EQ(value.type().id(), neug::DataTypeId::kTimestampMs);
  EXPECT_TRUE(value.IsNull());
}

// Parameters: folded CAST versus TIMESTAMP(), anchored versus fallback edge
// maintenance. Both plans use property-override evaluation for SET events.
class TemporalPredicateTransactions
    : public ::testing::TestWithParam<std::tuple<bool, bool>> {
 protected:
  using Counts = std::array<int64_t, 4>;
  using Key = std::pair<std::string, int64_t>;
  using Change = std::tuple<std::string, int64_t, std::string>;
  static constexpr const char* before = "2007-03-04 05:06:06.123";
  static constexpr const char* equal = "2007-03-04 05:06:07.123";
  static constexpr const char* after = "2007-03-04 05:06:08.123";

  void open() {
    neug::NeugDBConfig config(directory, 1);
    config.checkpoint_on_close = config.compact_on_close = false;
    config.enable_auto_compaction = config.checkpoint_after_recovery = false;
    require(db->Open(config), "Cannot open temporal fixture");
    connection = db->Connect();
  }
  void SetUp() override {
    for (const auto* name : {"NEUG_DISABLE_INDEX_REWRITE",
                             "NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE"}) {
      const auto* old = std::getenv(name);
      environment[name] = old ? std::optional<std::string>(old) : std::nullopt;
    }
    setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1);
    if (std::get<1>(GetParam()))
      setenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE", "1", 1);
    else
      unsetenv("NEUG_DISABLE_ANCHORED_FILL_MAINTENANCE");
    const auto* base = std::getenv("TMPDIR");
    auto pattern = (std::filesystem::path(base ? base : "/tmp") /
                    "neug-temporal-predicate-XXXXXX").string();
    require(mkdtemp(pattern.data()) != nullptr, "Cannot create temporal fixture");
    directory = pattern;
    db = std::make_unique<neug::NeugDB>();
    open();
    for (const auto* query : {
        "CREATE NODE TABLE Person(id INT64 PRIMARY KEY,n INT64 DEFAULT 0,conditional INT64 DEFAULT 0)",
        "CREATE NODE TABLE Post(id INT64 PRIMARY KEY,created TIMESTAMP)",
        "CREATE NODE TABLE Comment(id INT64 PRIMARY KEY,unused INT64,created TIMESTAMP)",
        "CREATE REL TABLE Author(FROM Post TO Person,FROM Comment TO Person)",
        "CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3}),(:Person {id:4})"})
      execute(query);
    for (const auto& [label, id, date] : std::vector<Change>{
             {"Post", 1, before}, {"Comment", 1, before},
             {"Post", 2, equal}, {"Comment", 2, after}}) {
      dates[{label, id}] = date;
      execute("CREATE(:" + label + " {id:" + std::to_string(id) +
              ",created:TIMESTAMP('" + date + "')})");
    }
    for (const auto& [label, id, person] :
         std::vector<std::tuple<std::string, int64_t, int64_t>>{
             {"Post", 1, 1}, {"Post", 1, 1}, {"Comment", 1, 1},
             {"Post", 2, 2}, {"Comment", 2, 3}, {"Comment", 2, 3}})
      execute("MATCH(m:" + label + "),(p:Person) WHERE m.id=" +
              std::to_string(id) + " AND p.id=" + std::to_string(person) +
              " CREATE(m)-[:Author]->(p)");
    cutoff = std::get<0>(GetParam())
        ? "CAST('" + std::string(equal) + "','TIMESTAMP')"
        : "TIMESTAMP('" + std::string(equal) + "')";
    source = "MATCH(m:Post:Comment)-[:Author]->(p:Person) ";
    execute("FILL Person(n) FROM (" + source + "WHERE m.created<" + cutoff +
            " RETURN p.id,COUNT(*))");
    execute("FILL Person(conditional) FROM (" + source +
            "RETURN p.id,SUM(CASE WHEN m.created<" + cutoff +
            " THEN 1 ELSE 0 END))");
    db->RefreshFillRegistry();
  }
  void TearDown() override {
    connection.reset();
    if (db) db->Close();
    db.reset();
    if (!directory.empty()) std::filesystem::remove_all(directory);
    for (const auto& [name, value] : environment) {
      if (value) setenv(name.c_str(), value->c_str(), 1);
      else unsetenv(name.c_str());
    }
  }
  void execute(const std::string& text) {
    const auto result = connection->Query(text);
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
  }
  std::vector<std::pair<int64_t, int64_t>> pairs(const std::string& text,
                                              bool timestamp = false) {
    const auto result = connection->Query(text, "read");
    require(static_cast<bool>(result), text +
        (result ? "" : "\n" + result.error().ToString()));
    const auto& response = result.value().response();
    std::vector<std::pair<int64_t, int64_t>> out;
    for (size_t row = 0; row < response.row_count(); ++row)
      out.emplace_back(response.arrays(0).int64_array().values(row),
          timestamp ? response.arrays(1).timestamp_array().values(row)
                    : response.arrays(1).int64_array().values(row));
    return out;
  }
  void check(Counts counts) {
    std::vector<std::pair<int64_t, int64_t>> expected, groups;
    for (size_t i = 0; i < counts.size(); ++i) {
      expected.emplace_back(i + 1, counts[i]);
      if (counts[i]) groups.emplace_back(i + 1, counts[i]);
    }
    EXPECT_EQ(pairs("MATCH(p:Person) RETURN p.id,p.n ORDER BY p.id"), expected);
    EXPECT_EQ(pairs("MATCH(p:Person) RETURN p.id,p.conditional ORDER BY p.id"), expected);
    EXPECT_EQ(pairs(source + "WHERE m.created<" + cutoff +
                    " RETURN p.id,COUNT(*) ORDER BY p.id"), groups);
    for (const auto* label : {"Post", "Comment"}) {
      std::vector<std::pair<int64_t, int64_t>> base;
      for (int64_t id : {1, 2})
        base.emplace_back(id, neug::DateTime(dates.at({label, id})).milli_second);
      EXPECT_EQ(pairs("MATCH(m:" + std::string(label) +
                      ") RETURN m.id,m.created ORDER BY m.id", true), base);
    }
  }
  void reopen() {
    connection.reset();
    db->CreateFinalCheckpoint();
    db->Close();
    open();
  }
  void setAP(const Change& change) {
    const auto& [label, id, date] = change;
    execute("MATCH(m:" + label + ") WHERE m.id=" + std::to_string(id) +
            " SET m.created=TIMESTAMP('" + date + "')");
    dates[{label, id}] = date;
  }
  void setTP(const std::vector<Change>& changes, bool commit) {
    connection.reset();
    {
      auto service = std::make_shared<neug::NeugDBService>(*db);
      auto session = service->AcquireSession();
      auto txn = session->GetUpdateTransaction();
      for (const auto& [label, id, date] : changes) {
        const auto vertex = txn.schema().get_vertex_label_id(label);
        neug::vid_t vid;
        require(txn.GetVertexIndex(vertex, neug::Property::from_int64(id), vid),
                "Missing temporal source");
        const auto property = txn.schema().get_vertex_schema(vertex)
                                  ->get_property_index("created");
        neug::Property value;
        value.set_datetime(neug::DateTime(date));
        require(txn.UpdateVertexProperty(vertex, vid, property, value),
                "Temporal property write failed");
      }
      if (commit) require(txn.Commit(), "Temporal transaction commit failed");
      else txn.Abort();
      service->Stop();
    }
    connection = db->Connect();
    if (commit)
      for (const auto& [label, id, date] : changes) dates[{label, id}] = date;
  }

  std::unique_ptr<neug::NeugDB> db;
  std::shared_ptr<neug::Connection> connection;
  std::map<std::string, std::optional<std::string>> environment;
  std::map<Key, std::string> dates;
  std::string directory, cutoff, source;
};

TEST_P(TemporalPredicateTransactions, APCrossingsPreserveTypedParallelWitnesses) {
  check({3, 0, 0, 0});
  setAP({"Post", 2, before});
  check({3, 1, 0, 0});
  setAP({"Comment", 2, before});
  check({3, 1, 2, 0});
  setAP({"Post", 1, equal});
  check({1, 1, 2, 0});
  setAP({"Comment", 1, after});
  check({0, 1, 2, 0});
  setAP({"Comment", 2, after});
  check({0, 1, 0, 0});
  setAP({"Post", 2, equal});
  check({0, 0, 0, 0});
  setAP({"Post", 2, after});
  check({0, 0, 0, 0});
  setAP({"Post", 1, before});
  setAP({"Post", 1, before}); // A no-op SET cannot duplicate contributions.
  check({2, 0, 0, 0});
  execute("MATCH(m:Post {id:1})-[e:Author]->() DELETE e");
  check({0, 0, 0, 0});
  execute("MATCH(m:Post {id:1}),(p:Person {id:1}) CREATE(m)-[:Author]->(p)");
  check({1, 0, 0, 0});
  reopen();
  check({1, 0, 0, 0});
}

TEST_P(TemporalPredicateTransactions, TPAbortCommitAndReloadKeepPredicateState) {
  Counts previous{3, 0, 0, 0};
  check(previous);
  const std::vector<std::pair<std::vector<Change>, Counts>> steps{
      {{{"Post", 2, before}, {"Comment", 2, before}}, {3, 1, 2, 0}},
      {{{"Post", 1, equal}, {"Comment", 1, after}}, {0, 1, 2, 0}},
      {{{"Post", 2, equal}, {"Comment", 2, after}}, {0, 0, 0, 0}},
      {{{"Post", 1, before}, {"Comment", 1, before}}, {3, 0, 0, 0}},
      {{{"Post", 2, after}}, {3, 0, 0, 0}}};
  for (const auto& [changes, next] : steps) {
    setTP(changes, false);
    check(previous);
    setTP(changes, true);
    check(next);
    reopen();
    check(next);
    previous = next;
  }
}

INSTANTIATE_TEST_SUITE_P(CastAndFunctionWithBothMaintenancePaths,
    TemporalPredicateTransactions,
    ::testing::Combine(::testing::Bool(), ::testing::Bool()));
}  // namespace
