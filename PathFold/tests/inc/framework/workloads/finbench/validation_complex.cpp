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

#include <algorithm>
#include <cmath>
#include <iostream>
#include <set>
#include <unordered_map>
#include <unordered_set>

namespace inc_test::finbench {
bool validateComplexAggregates(neug::NeugDB& db, const IndexSpec& spec,
                               const std::string& stage) {
  if (spec.name != "finbench_tcr10" && spec.name != "finbench_tcr11" &&
      spec.name != "finbench_tcr13") return true;
  auto& graph = db.graph();
  const auto& schema = db.schema();
  const auto lower = neug::DateTime("2021-07-23 06:10:16.747").milli_second;
  const auto upper = neug::DateTime("2022-11-29 02:52:22.640").milli_second;
  size_t checked = 0, mismatches = 0;
  auto check = [&](bool equal) { ++checked; mismatches += !equal; };
  auto amountEqual = [](const neug::Property& value, long double expected) {
    return value.type() == neug::DataTypeId::kDouble && std::isfinite(value.as_double()) &&
        std::abs(static_cast<long double>(value.as_double()) - expected) <=
            1e-9L + 1e-12L * std::abs(expected);
  };
  auto inWindow = [&](const neug::Property& value) {
    return value.type() == neug::DataTypeId::kTimestampMs &&
           lower < value.as_datetime().milli_second && value.as_datetime().milli_second < upper;
  };
  if (spec.name == "finbench_tcr10") {
    const auto person = schema.get_vertex_label_id("Person");
    const auto company = schema.get_vertex_label_id("Company");
    const auto invest = schema.get_edge_label_id("PersonInvestCompany");
    const auto view = graph.GetGenericOutgoingGraphView(person, company, invest, 0);
    const auto dates = graph.GetEdgeDataAccessor(person, company, invest, "timestamp");
    std::vector<std::vector<neug::vid_t>> companies(graph.LidNum(person));
    std::vector<std::vector<neug::vid_t>> investors(graph.LidNum(company));
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t p) {
      const auto edges = view.get_edges(p);
      for (auto e = edges.begin(); e != edges.end(); ++e)
        if (inWindow(dates.get_data(e))) companies[p].push_back(e.get_vertex());
      auto& unique = companies[p];
      std::sort(unique.begin(), unique.end());
      unique.erase(std::unique(unique.begin(), unique.end()), unique.end());
      for (auto c : unique) investors[c].push_back(p);
    });
    const auto column = graph.GetVertexPropertyColumn(person,
        schema.get_vertex_schema(person)->get_property_index("tcr10InvestCompanyCount"));
    const auto intersection = schema.get_edge_label_id("FINBENCH_TCR10_INTERSECTION");
    const auto pairs = graph.GetGenericOutgoingGraphView(person, person, intersection, 0);
    const auto values = graph.GetEdgeDataAccessor(person, person, intersection, "sharedCompanyCount");
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t p) {
      check(column->get_prop(p).as_int64() == static_cast<int64_t>(companies[p].size()));
      std::unordered_map<neug::vid_t, int64_t> expected;
      for (auto c : companies[p])
        for (auto other : investors[c]) if (other != p) ++expected[other];
      const auto edges = pairs.get_edges(p);
      for (auto e = edges.begin(); e != edges.end(); ++e) {
        const auto found = expected.find(e.get_vertex());
        check(found != expected.end() && values.get_data(e).as_int64() == found->second);
        if (found != expected.end()) expected.erase(found);
      }
      mismatches += expected.size();
    });
  } else if (spec.name == "finbench_tcr11") {
    const auto person = schema.get_vertex_label_id("Person");
    const auto loan = schema.get_vertex_label_id("Loan");
    const auto guarantee = schema.get_edge_label_id("PersonGuaranteePerson");
    const auto guarantees = graph.GetGenericOutgoingGraphView(person, person, guarantee, 0);
    const auto dates = graph.GetEdgeDataAccessor(person, person, guarantee, "timestamp");
    const auto applications = graph.GetGenericOutgoingGraphView(person, loan,
        schema.get_edge_label_id("PersonApplyLoan"), 0);
    std::vector<std::vector<neug::vid_t>> neighbors(graph.LidNum(person)), loans(graph.LidNum(person));
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t p) {
      const auto edges = guarantees.get_edges(p);
      for (auto e = edges.begin(); e != edges.end(); ++e)
        if (inWindow(dates.get_data(e))) neighbors[p].push_back(e.get_vertex());
      for (auto l : applications.get_edges(p)) loans[p].push_back(l);
    });
    const auto amounts = graph.GetVertexPropertyColumn(loan,
        schema.get_vertex_schema(loan)->get_property_index("loanAmount"));
    const auto actualSum = graph.GetVertexPropertyColumn(person,
        schema.get_vertex_schema(person)->get_property_index("tcr11LoanAmount"));
    const auto actualCount = graph.GetVertexPropertyColumn(person,
        schema.get_vertex_schema(person)->get_property_index("tcr11LoanCount"));
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t source) {
      std::unordered_set<neug::vid_t> visited{source}, reachable;
      std::vector<neug::vid_t> frontier{source};
      for (int depth = 1; depth <= 5 && !frontier.empty(); ++depth) {
        std::vector<neug::vid_t> next;
        for (auto p : frontier)
          for (auto other : neighbors[p]) {
            // A positive-length cycle may include source's own loans.
            reachable.insert(other);
            if (visited.insert(other).second) next.push_back(other);
          }
        frontier = std::move(next);
      }
      std::set<neug::vid_t> uniqueLoans;
      for (auto p : reachable) uniqueLoans.insert(loans[p].begin(), loans[p].end());
      long double sum = 0;
      for (auto l : uniqueLoans) {
        const auto amount = amounts->get_prop(l);
        if (amount.type() != neug::DataTypeId::kEmpty) sum += amount.as_double();
      }
      check(actualCount->get_prop(source).as_int64() == static_cast<int64_t>(uniqueLoans.size()));
      check(amountEqual(actualSum->get_prop(source), sum));
    });
  } else {
    const auto account = schema.get_vertex_label_id("Account");
    const auto company = schema.get_vertex_label_id("Company");
    const auto own = graph.GetGenericOutgoingGraphView(company, account,
        schema.get_edge_label_id("CompanyOwnAccount"), 0);
    std::vector<int64_t> owners(graph.LidNum(account), 0);
    graph.GetVertexSet(company, 0).foreach_vertex([&](neug::vid_t c) {
      for (auto a : own.get_edges(c)) ++owners[a];
    });
    const auto transfer = schema.get_edge_label_id("AccountTransferAccount");
    const auto transfers = graph.GetGenericOutgoingGraphView(account, account, transfer, 0);
    const auto dates = graph.GetEdgeDataAccessor(account, account, transfer, "timestamp");
    const auto amounts = graph.GetEdgeDataAccessor(account, account, transfer, "amount");
    const auto aggregate = schema.get_edge_label_id("FINBENCH_TCR13_TRANSFER_AGG");
    const auto actual = graph.GetGenericOutgoingGraphView(account, account, aggregate, 0);
    const auto values = graph.GetEdgeDataAccessor(account, account, aggregate, "transferAmount");
    graph.GetVertexSet(account, 0).foreach_vertex([&](neug::vid_t source) {
      std::unordered_map<neug::vid_t, long double> expected;
      const auto edges = transfers.get_edges(source);
      for (auto e = edges.begin(); e != edges.end(); ++e) {
        const auto destination = e.get_vertex();
        if (owners[destination] && inWindow(dates.get_data(e)))
          expected[destination] += static_cast<long double>(amounts.get_data(e).as_double()) * owners[destination];
      }
      const auto pairs = actual.get_edges(source);
      for (auto e = pairs.begin(); e != pairs.end(); ++e) {
        const auto found = expected.find(e.get_vertex());
        check(found != expected.end() && amountEqual(values.get_data(e), found->second));
        if (found != expected.end()) expected.erase(found);
      }
      mismatches += expected.size();
    });
  }
  std::cout << "FINBENCH_ORACLE index=" << spec.name << " stage=" << stage
            << " checked=" << checked << " mismatches=" << mismatches << '\n';
  return mismatches == 0;
}
}
