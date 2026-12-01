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
#include "framework/workloads/finbench/validation.h"

#include <cmath>
#include <iostream>
#include <map>
#include <stdexcept>

namespace inc_test::finbench {
bool validateAggregates(neug::NeugDB& db, const IndexSpec& spec,
                        const std::string& stage) {
  if (spec.name != "finbench_tcr6" && spec.name != "finbench_tcr7" &&
      spec.name != "finbench_tcr9") return validateComplexAggregates(db, spec, stage);
  auto& graph = db.graph();
  const auto& schema = db.schema();
  const auto account = schema.get_vertex_label_id("Account");
  const auto lower = neug::DateTime("2021-07-23 06:10:16.747").milli_second;
  const auto upper = neug::DateTime("2022-11-29 02:52:22.640").milli_second;
  struct Totals {
    int64_t in_count = 0, out_count = 0, pairs = 0;
    long double in_amount = 0, out_amount = 0, deposits = 0, repays = 0;
  };
  std::vector<Totals> totals(graph.LidNum(account));
  auto visit = [&](const char* source, const char* destination, const char* name,
                   const auto& consume) {
    const auto src = schema.get_vertex_label_id(source);
    const auto dst = schema.get_vertex_label_id(destination);
    const auto label = schema.get_edge_label_id(name);
    const auto view = graph.GetGenericOutgoingGraphView(src, dst, label, 0);
    const auto amounts = graph.GetEdgeDataAccessor(src, dst, label, "amount");
    const auto timestamps = graph.GetEdgeDataAccessor(src, dst, label, "timestamp");
    graph.GetVertexSet(src, 0).foreach_vertex([&](neug::vid_t vertex) {
      auto adjacent = view.get_edges(vertex);
      for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
        const auto amount = amounts.get_data(edge);
        const auto timestamp = timestamps.get_data(edge);
        if (amount.type() == neug::DataTypeId::kEmpty ||
            timestamp.type() == neug::DataTypeId::kEmpty) continue;
        const auto time = timestamp.as_datetime().milli_second;
        if (lower < time && time < upper && amount.as_double() > 0)
          consume(vertex, edge.get_vertex(), amount.as_double());
      }
    });
  };
  auto transfer = [&](neug::vid_t src, neug::vid_t dst, double amount) {
    ++totals[src].out_count;
    totals[src].out_amount += amount;
    ++totals[dst].in_count;
    totals[dst].in_amount += amount;
  };
  visit("Account", "Account", "AccountTransferAccount", transfer);
  if (spec.name == "finbench_tcr7")
    visit("Account", "Account", "AccountWithdrawAccount", transfer);
  if (spec.name == "finbench_tcr9") {
    using Key = std::pair<neug::vid_t, neug::vid_t>;
    std::map<Key, std::vector<double>> repayments;
    visit("Account", "Loan", "AccountRepayLoan",
          [&](auto a, auto loan, double amount) { repayments[{a, loan}].push_back(amount); });
    visit("Loan", "Account", "LoanDepositAccount", [&](auto loan, auto a, double deposit) {
      const auto it = repayments.find({a, loan});
      if (it == repayments.end()) return;
      for (const auto repay : it->second) {
        if (!(0.0 * repay < deposit && deposit < 1000000000.0 * repay)) continue;
        ++totals[a].pairs;
        totals[a].deposits += deposit;
        totals[a].repays += repay;
      }
    });
  }
  size_t checked = 0, mismatches = 0;
  auto check = [&](const std::string& name, bool integer, const auto& expected) {
    const auto column = graph.GetVertexPropertyColumn(account,
        schema.get_vertex_schema(account)->get_property_index(name));
    graph.GetVertexSet(account, 0).foreach_vertex([&](neug::vid_t vertex) {
      const auto actual = column->get_prop(vertex);
      const long double want = expected(totals[vertex]);
      const bool equal = integer
          ? actual.type() == neug::DataTypeId::kInt64 && actual.as_int64() == want
          : actual.type() == neug::DataTypeId::kDouble && std::isfinite(actual.as_double()) &&
                std::abs(static_cast<long double>(actual.as_double()) - want) <=
                    1e-9L + 1e-12L * std::abs(want);
      ++checked;
      if (!equal && ++mismatches <= 10)
        std::cerr << "FINBENCH_ORACLE mismatch column=" << name << " vertex=" << vertex
                  << " expected=" << want << " actual=" << actual.to_string() << '\n';
    });
  };
  const bool six = spec.name == "finbench_tcr6";
  const std::string prefix = six ? "tcr6Transfer" : spec.name == "finbench_tcr7" ? "tcr7" : "tcr9Transfer";
  check(prefix + "InCount", true, [](const auto& v) { return v.in_count; });
  check(prefix + (six ? "InSum" : "InAmount"), false, [](const auto& v) { return v.in_amount; });
  if (!six) {
    check(prefix + "OutCount", true, [](const auto& v) { return v.out_count; });
    check(prefix + "OutAmount", false, [](const auto& v) { return v.out_amount; });
  }
  if (spec.name == "finbench_tcr9") {
    check("tcr9LoanPairCount", true, [](const auto& v) { return v.pairs; });
    check("tcr9DepositAmount", false, [](const auto& v) { return v.deposits; });
    check("tcr9RepayAmount", false, [](const auto& v) { return v.repays; });
  }
  std::cout << "FINBENCH_ORACLE index=" << spec.name << " stage=" << stage
            << " checked=" << checked << " mismatches=" << mismatches << '\n';
  return mismatches == 0;
}

bool compareAggregateSnapshots(const std::vector<std::string>& left,
                               const std::vector<std::string>& right,
                               const std::string& stage) {
  // canonical_row is length-prefixed: never split property strings on ';'.
  using Rows = std::map<std::string, std::vector<long double>>;
  auto decode = [](const auto& input) {
    Rows rows;
    for (const auto& row : input) {
      size_t position = row.find(':') + 1;
      if (!position) throw std::runtime_error("Malformed FinBench snapshot");
      std::string key = row.substr(0, position);
      std::vector<long double> amounts;
      while (position < row.size()) {
        const auto begin = position;
        const auto separator = row.find(':', position);
        const int type = std::stoi(row.substr(position, separator - position));
        position = separator + 1;
        if (row.at(position) == 'N') {
          position += 2;
          key += row.substr(begin, position - begin);
          continue;
        }
        if (row.at(position++) != 'V') throw std::runtime_error("Malformed snapshot value");
        const auto colon = row.find(':', position);
        const auto length = std::stoull(row.substr(position, colon - position));
        const auto value = row.substr(colon + 1, length);
        position = colon + 1 + length;
        if (row.at(position++) != ';') throw std::runtime_error("Malformed snapshot length");
        if (type == neug::Array::kDoubleArray || type == neug::Array::kFloatArray) {
          amounts.push_back(std::stold(value));
          key += std::to_string(type) + ":F;";
        } else key += row.substr(begin, position - begin);
      }
      if (!rows.emplace(std::move(key), std::move(amounts)).second)
        throw std::runtime_error("Expected unique FinBench snapshot keys");
    }
    return rows;
  };
  const auto a = decode(left), b = decode(right);
  size_t mismatches = a.size() == b.size() ? 0 : 1;
  long double maximum_error = 0;
  for (const auto& [key, values] : a) {
    const auto found = b.find(key);
    if (found == b.end() || values.size() != found->second.size()) { ++mismatches; continue; }
    for (size_t i = 0; i < values.size(); ++i) {
      const auto other = found->second[i];
      const auto error = std::abs(values[i] - other);
      maximum_error = std::max(maximum_error, error);
      if (!std::isfinite(values[i]) || !std::isfinite(other) ||
          error > 1e-9L + 1e-12L * std::max(std::abs(values[i]), std::abs(other))) ++mismatches;
    }
  }
  std::cout << "FINBENCH_SNAPSHOT stage=" << stage << " rows=" << a.size()
            << " mismatches=" << mismatches << " max_absolute_error=" << maximum_error
            << " atol=1e-9 rtol=1e-12\n";
  return mismatches == 0;
}
}
