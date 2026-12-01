/**
 * Copyright 2020 Alibaba Group Holding Limited.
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

/**
 * This file is originally from the Kùzu project
 * (https://github.com/kuzudb/kuzu) Licensed under the MIT License. Modified by
 * Zhou Xiaoli in 2025 to support Neug-specific features.
 */

#include "neug/compiler/binder/bound_statement_rewriter.h"

#include <chrono>
#include <cstdlib>
#include <string_view>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/bound_statement_visitor.h"
#include "neug/compiler/binder/expression/literal_expression.h"
#include "neug/compiler/binder/expression/scalar_function_expression.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/rewriter/bound_rewrite_trace.h"
#include "neug/compiler/binder/rewriter/computation_prefix_rewriter.h"
#include "neug/compiler/binder/rewriter/distinct_count_partition_normalizer.h"
#include "neug/compiler/binder/rewriter/filtered_count_normalizer.h"
#include "neug/compiler/binder/rewriter/match_clause_pattern_label_rewriter.h"
#include "neug/compiler/binder/rewriter/normalized_query_part_match_rewriter.h"
#include "neug/compiler/binder/rewriter/partial_count_rewriter.h"
#include "neug/compiler/binder/rewriter/rewrite_events.h"
#include "neug/compiler/binder/rewriter/rewrite_order.h"
#include "neug/compiler/binder/rewriter/rewrite_stage_profile.h"
#include "neug/compiler/binder/rewriter/rewriter_v4.h"
#include "neug/compiler/binder/rewriter/same_attribute_edge_rewriter.h"
#include "neug/compiler/binder/rewriter/with_clause_projection_rewriter.h"
#include "neug/compiler/binder/visitor/default_type_solver.h"
#include "neug/fill/config.h"
#include "glog/logging.h"

#include <mutex>
#include <unordered_map>

namespace neug {
namespace binder {
namespace {
using namespace common;

// WHERE b = true, WHERE true = b and WHERE b have the same three-valued
// Boolean semantics. Canonicalize the bound predicate, including equalities
// synthesized by MATCH property maps, before either estimation or rewriting.
// Do not rewrite projections or move a predicate across an OPTIONAL boundary.
std::shared_ptr<Expression> normalizeBooleanPredicate(
    const std::shared_ptr<Expression>& expression) {
  if (!expression || expression->getDataType().getLogicalTypeID() != LogicalTypeID::BOOL)
    return expression;
  const auto trueLiteral = [](const std::shared_ptr<Expression>& value) {
    if (value->expressionType != ExpressionType::LITERAL ||
        value->getDataType().getLogicalTypeID() != LogicalTypeID::BOOL) return false;
    const auto& literal = value->constCast<LiteralExpression>();
    return !literal.isNull() && literal.getValue().getValue<bool>();
  };
  if (expression->expressionType == ExpressionType::EQUALS && expression->getNumChildren() == 2) {
    for (uint32_t i = 0; i < 2; ++i) {
      const auto& other = expression->getChild(1 - i);
      if (trueLiteral(expression->getChild(i)) &&
          other->getDataType().getLogicalTypeID() == LogicalTypeID::BOOL)
        return normalizeBooleanPredicate(other);
    }
  }
  const auto kind = expression->expressionType;
  if (kind != ExpressionType::AND && kind != ExpressionType::OR &&
      kind != ExpressionType::XOR && kind != ExpressionType::NOT) return expression;
  expression_vector children;
  bool changed = false;
  for (const auto& child : expression->getChildren()) {
    auto normalized = normalizeBooleanPredicate(child);
    changed |= normalized != child;
    children.push_back(std::move(normalized));
  }
  if (!changed) return expression;
  // Bound expressions can also be referenced by a projection. Rebuild only
  // the changed Boolean path instead of mutating such shared expressions.
  const auto& scalar = expression->constCast<ScalarFunctionExpression>();
  auto uniqueName = ScalarFunctionExpression::getUniqueName(scalar.getFunction().name, children);
  auto normalized = std::make_shared<ScalarFunctionExpression>(kind,
      scalar.getFunction().copy(), scalar.getBindData()->copy(), std::move(children), std::move(uniqueName));
  normalized->setParsedName(expression->getParsedName());
  normalized->setRawNameVariables(expression->getRawNameVariables());
  if (expression->hasAlias()) normalized->setAlias(expression->getAlias());
  return normalized;
}

class BooleanPredicateNormalizer final : public BoundStatementVisitor {
 protected:
  void visitRegularQueryUnsafe(BoundStatement& statement) override {
    auto& query = statement.cast<BoundRegularQuery>();
    for (auto* part : query.getPreQueryPartUnsafe()) visitQueryPartUnsafe(*part);
    BoundStatementVisitor::visitRegularQueryUnsafe(statement);
    if (auto* post = query.getPostSingleQueryUnsafe()) visitSingleQueryUnsafe(*post);
  }
  void visitQueryPartUnsafe(NormalizedQueryPart& part) override {
    for (uint32_t i = 0; i < part.getNumReadingClause(); ++i) {
      auto* clause = part.getReadingClause(i);
      clause->setPredicate(normalizeBooleanPredicate(clause->getPredicate()));
    }
    part.setProjectionBodyPredicate(normalizeBooleanPredicate(part.getProjectionBodyPredicate()));
  }
};
// Whole-statement FILL rewrite passes that run before RewriterV4, in this
// order. Each sees the statement as left by the passes before it. A pass with
// a condition runs only when the condition holds for this statement.
struct FillPrePass {
  const char* stage;  // RewriteStageTimer name
  void (*apply)(BoundStatement&, main::ClientContext&, Binder*);
  // The pass as a route of the longest order (rewrite_order.h).
  FillPrePassRoute (*prepare)(BoundStatement&, main::ClientContext&, Binder*);
};

// Edge subsets keep every original clause, so later passes still see (and
// may rewrite) the attribute paths that prove them.
constexpr FillPrePass kFillPrePasses[] = {
    {"prepass.partitioned_counts", rewritePartitionedCounts,
     preparePartitionedCountsRoute},
    {"prepass.same_attribute_edges", rewriteSameAttributeEdges,
     prepareSameAttributeEdgesRoute},
    {"prepass.distinct_endpoint_paths", rewriteDistinctEndpointPaths,
     prepareDistinctEndpointPathsRoute},
    {"prepass.shared_endpoint_keys", rewriteSharedEndpointKeys,
     prepareSharedEndpointKeysRoute},
    {"prepass.computation_prefixes", rewriteComputationPrefixes,
     prepareComputationPrefixesRoute},
    {"prepass.partial_counts", rewritePartialCounts,
     preparePartialCountsRoute},
};
// The longest order covers read-only queries; statements with updates keep
// the legacy order (their indexed SET routes are outside Algorithm 1).
bool readOnlyQuery(const BoundStatement& statement) {
  if (statement.getStatementType() != StatementType::QUERY) return false;
  const auto& regular = statement.constCast<BoundRegularQuery>();
  for (size_t q = 0; q < regular.getNumSingleQueries(); ++q) {
    const auto* query = regular.getSingleQuery(q);
    for (size_t p = 0; p < query->getNumQueryParts(); ++p)
      if (query->getQueryPart(p)->hasUpdatingClause()) return false;
  }
  return true;
}
}  // namespace

void BoundStatementRewriter::rewrite(BoundStatement& boundStatement,
                                     main::ClientContext& clientContext, Binder* binder) {
  // Source query binding can recursively invoke this method. The outer timer
  // already includes those calls, so log only the outermost rewrite.
  static thread_local uint32_t rewriteDepth = 0;
  struct RewriteDepthGuard {
    uint32_t& depth;
    explicit RewriteDepthGuard(uint32_t& depth) : depth(depth) { ++depth; }
    ~RewriteDepthGuard() { --depth; }
  } depthGuard(rewriteDepth);
  // A rewrite nested in a route's source-query binding admits everything.
  SuspendedRouteAdmission suspendedAdmission;
  RewriteStageProfileScope stageProfile(rewriteDepth == 1);
  RewriteStageTimer rewriteTimer(rewriteDepth == 1 ? "rewrite" : "rewrite.nested");
  RewriteStageTimer normalizeTimer("normalize.bound");
  BoundRewriteTraceQueryScope traceScope(boundStatement, clientContext);
  //   auto withClauseProjectionRewriter = WithClauseProjectionRewriter();
  //   withClauseProjectionRewriter.visitUnsafe(boundStatement);

  auto normalizedQueryPartMatchRewriter =
      NormalizedQueryPartMatchRewriter(&clientContext);
  normalizedQueryPartMatchRewriter.visitUnsafe(boundStatement);

  auto matchClausePatternLabelRewriter =
      MatchClausePatternLabelRewriter(clientContext);
  matchClausePatternLabelRewriter.visitUnsafe(boundStatement);

  auto defaultTypeSolver = DefaultTypeSolver();
  defaultTypeSolver.visit(boundStatement);

  BooleanPredicateNormalizer predicateNormalizer;
  predicateNormalizer.visitUnsafe(boundStatement);

  normalizeTimer.stop();
  traceScope.normalized();

  const auto* disableEnv =
      neug::fill::env(neug::fill::Flag::DisableIndexRewrite);
  if (disableEnv != nullptr && std::string_view(disableEnv) == "1") {
    return;
  }

  const auto* profileEnv =
      neug::fill::env(neug::fill::Flag::ProfileIndexRewrite);
  const auto profileIndexRewrite =
      profileEnv != nullptr && std::string_view(profileEnv) == "1";
  const auto rewriteStarted = std::chrono::steady_clock::now();

  // Every failure of the FILL stage is reported as IndexRewriteFailure; the
  // caller binds the statement again without index rewriting (audit A4).
  try {
    // Computation prefixes use the same explicit replay cursor as local V4
    // substitutions. Partial counts remain in the independently prepared legacy
    // route until that pass can account for every substitution in the cursor.
    if (binder != nullptr) binder->resetIndexRewriteApplied();
    if (rewriteDepth == 1) resetBoundFillSources();
    // Read-only statements (longest-first order, rewrite_order.h): the
    // pre-passes are proved here and run as routes in RewriterV4's per-stage
    // loop. Statements with updates: they run here, before RewriterV4.
    const bool longestOrder = readOnlyQuery(boundStatement);
    std::vector<RewriterV4::PrePassRoute> prePassRoutes;
    for (const auto& pass : kFillPrePasses) {
      RewriteStageTimer timer(pass.stage);
      if (!longestOrder) {
        pass.apply(boundStatement, clientContext, binder);
      } else if (auto route = pass.prepare(boundStatement, clientContext, binder)) {
        prePassRoutes.push_back({pass.stage, std::move(route)});
      }
    }
    RewriterV4 rewriter(&clientContext, binder);
    if (longestOrder) rewriter.useLongestOrder(std::move(prePassRoutes), &boundStatement);
    // Expose per-anchor DISTINCT counts and filtered OPTIONAL counts to FILL
    // COUNT reads; restore unconsumed normalizations in reverse order.
    // [merge] Option A: in the default greedy mode the rewrite routes are
    // develop's. The normalizers would otherwise pre-empt develop's
    // conditional optional count and disjoint-suffix DISTINCT rollup routes
    // (and their physical operators). They run in selection's modes,
    // NEUG_INDEX_REWRITE_SEARCH_MODE=heuristic|search.
    const auto* normalizerMode =
        neug::fill::env(neug::fill::Flag::IndexRewriteSearchMode);
    const bool selectionNormalizers = normalizerMode != nullptr &&
        (std::string_view(normalizerMode) == "heuristic" ||
         std::string_view(normalizerMode) == "search");
    const auto distinctPartitions = timeRewriteStage("normalize.distinct_partitions", [&] {
      return selectionNormalizers
          ? normalizeDistinctCountPartitions(boundStatement, clientContext, binder)
          : nullptr;
    });
    const auto filteredCounts = timeRewriteStage("normalize.filtered_counts", [&] {
      return selectionNormalizers
          ? normalizeFilteredCounts(boundStatement, clientContext, binder)
          : nullptr;
    });
    if (!profileIndexRewrite) {
      timeRewriteStage("v4.visit", [&] { rewriter.visitUnsafe(boundStatement); });
      restoreUnusedFilteredCounts(filteredCounts);
      restoreUnusedDistinctCountPartitions(distinctPartitions);
      predicateNormalizer.visitUnsafe(boundStatement);
      return;
    }
    timeRewriteStage("v4.visit", [&] { rewriter.visitUnsafe(boundStatement); });
    restoreUnusedFilteredCounts(filteredCounts);
    restoreUnusedDistinctCountPartitions(distinctPartitions);
    predicateNormalizer.visitUnsafe(boundStatement);
    const auto elapsedUs = std::chrono::duration<double, std::micro>(
                               std::chrono::steady_clock::now() - rewriteStarted)
                               .count();
    const auto* label =
        neug::fill::env(neug::fill::Flag::IndexRewriteProfileLabel);
    if (rewriteDepth == 1) {
      LOG(INFO) << "NEUG_INDEX_REWRITE_PROFILE label="
                << (label == nullptr ? "unlabeled" : label)
                << " elapsed_us=" << elapsedUs;
    }
  } catch (const IndexRewriteFailure&) {
    throw;
  } catch (const std::exception& error) {
    throw IndexRewriteFailure(error.what());
  }
}

void noteContainedIndexRewriteFailure(const std::string& reason,
                                      const char* where,
                                      uint64_t committedAtStart,
                                      uint64_t committedDiscarded) {
  static std::mutex mutex;
  static std::unordered_map<std::string, uint64_t> occurrences;
  uint64_t occurrence;
  {
    std::lock_guard<std::mutex> lock(mutex);
    occurrence = ++occurrences[reason];
  }
  ++containedIndexRewriteFailures;
  VLOG(1) << "FILL_REWRITE_CONTAINED where=" << where
          << " contained_failures=" << containedIndexRewriteFailures
          << " committed_at_start=" << committedAtStart
          << " committed_discarded=" << committedDiscarded
          << " occurrence=" << occurrence << " reason=" << reason;
  if ((occurrence & (occurrence - 1)) == 0) {
    LOG(WARNING) << "FILL index rewrite failed; the query runs without index "
                    "rewriting (occurrence "
                 << occurrence << " of this failure): " << reason;
  }
}

}  // namespace binder
}  // namespace neug
