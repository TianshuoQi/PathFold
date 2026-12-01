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
// develop 69b0c9f3's cardinality estimator, kept verbatim as the default
// estimates of the query path (merge S2). selection's estimator forwards
// here unless NEUG_CARDINALITY_ESTIMATOR=selection.
#pragma once

#include "neug/compiler/binder/query/query_graph.h"
#include "neug/compiler/common/types/types.h"
#include "neug/compiler/planner/operator/extend/logical_recursive_extend.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/storage/stats/table_stats.h"

namespace neug {
namespace main {
class ClientContext;
}  // namespace main

namespace transaction {
class Transaction;
}  // namespace transaction

namespace planner {

class LogicalAggregate;

class LegacyCardinalityEstimator {
 public:
  LegacyCardinalityEstimator() : context{nullptr} {};
  explicit LegacyCardinalityEstimator(main::ClientContext* context)
      : context{context} {}
  DELETE_COPY_DEFAULT_MOVE(LegacyCardinalityEstimator);
  // Fresh per-plan state, as develop's per-Planner estimator had.
  void resetPlanningState() {
    nodeTableStats.clear();
    nodeIDName2dom.clear();
    perQueryGraphNodeIDName2dom.clear();
  }

  // TODO(Xiyang): revisit this init at some point. Maybe we should init while
  // enumerating.
  void initNodeIDDom(const transaction::Transaction* transaction,
                     const binder::QueryGraph& queryGraph);
  void addNodeIDDomAndStats(
      const transaction::Transaction* transaction,
      const binder::Expression& nodeID,
      const std::vector<common::table_id_t>& tableIDs);
  void addPerQueryGraphNodeIDDom(const binder::Expression& nodeID,
                                 cardinality_t numNodes);
  void clearPerQueryGraphStats();

  cardinality_t estimateScanNode(const LogicalOperator& op) const;
  cardinality_t estimateHashJoin(
      const std::vector<binder::expression_pair>& joinConditions,
      const LogicalOperator& probeOp, const LogicalOperator& buildOp) const;
  cardinality_t estimateCrossProduct(const LogicalOperator& probeOp,
                                     const LogicalOperator& buildOp) const;
  cardinality_t estimateIntersect(
      const binder::expression_vector& joinNodeIDs,
      const LogicalOperator& probeOp,
      const std::vector<LogicalOperator*>& buildOps) const;
  cardinality_t estimateFlatten(const LogicalOperator& childOp,
                                f_group_pos groupPosToFlatten) const;
  cardinality_t estimateFilter(const LogicalOperator& childOp,
                               const binder::Expression& predicate) const;
  cardinality_t estimateAggregate(const LogicalAggregate& op) const;
  cardinality_t estimateGetV(
      const planner::LogicalRecursiveExtend& extend) const;
  cardinality_t estimateGetV(const planner::LogicalExtend& extend) const;

  double getExtensionRate(const binder::RelExpression& rel,
                          const binder::NodeExpression& boundNode,
                          const transaction::Transaction* transaction) const;
  double getExtensionRate(const binder::RelExpression& rel,
                          const common::table_id_vector_t& tableIDs,
                          const binder::NodeExpression& boundNode,
                          const transaction::Transaction* transaction) const;

  cardinality_t multiply(double extensionRate, cardinality_t card) const;

  cardinality_t getNumNodes(
      const transaction::Transaction* transaction,
      const std::vector<common::table_id_t>& tableIDs) const;

 private:
  cardinality_t getNodeIDDom(const std::string& nodeIDName) const;
  cardinality_t getNumRels(
      const transaction::Transaction* transaction,
      const std::vector<common::table_id_t>& tableIDs) const;

 private:
  main::ClientContext* context;
  // TODO(Guodong): Extend this to cover rel tables.
  std::unordered_map<common::table_id_t, storage::TableStats> nodeTableStats;
  // The domain of nodeID is defined as the number of unique value of nodeID,
  // i.e. num nodes.
  std::unordered_map<std::string, cardinality_t> nodeIDName2dom;
  // additional per-query-graph statistics for nodeIDName2dom (e.g. from
  // correlated expressions) when estimating the cardinality of a node we will
  // use the minimum of the estimations from nodeIDName2dom and
  // perQueryGraphNodeIDName2dom when we start enumerating a new query graph we
  // will reset this map
  std::unordered_map<std::string, cardinality_t> perQueryGraphNodeIDName2dom;
};

}  // namespace planner
}  // namespace neug
