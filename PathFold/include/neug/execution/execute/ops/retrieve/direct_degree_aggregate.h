/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include "neug/execution/execute/operator.h"

namespace neug::execution::ops {

// Stream a mandatory neighbor expansion into a conditional integer SUM.
// Matching is structural; no query, schema, or materialization names are used.
class ConditionalNeighborSumAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
                                    const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kEdge, OpKind::kProject, OpKind::kGroupBy};
  }
};

// Filtered vertex identity inequality followed by a non-null edge-weight SUM.
class FilteredNeighborSumAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
                                    const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kEdge, OpKind::kSelect, OpKind::kProject, OpKind::kGroupBy};
  }
};

class DirectDegreeAggregateOprBuilder : public IOperatorBuilder {
 public:
  explicit DirectDegreeAggregateOprBuilder(bool has_get_v)
      : has_get_v_(has_get_v) {}

  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (has_get_v_) {
      return {OpKind::kScan, OpKind::kEdge, OpKind::kVertex,
              OpKind::kProject, OpKind::kGroupBy};
    }
    return {OpKind::kScan, OpKind::kEdge, OpKind::kProject,
            OpKind::kGroupBy};
  }

 private:
  bool has_get_v_;
};

class CreatorLikesAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan,    OpKind::kEdge,    OpKind::kVertex,
            OpKind::kEdge,    OpKind::kProject, OpKind::kGroupBy};
  }
};

// Fuses the compact Scan -> Edge(V) -> Edge(V) -> Project -> GroupBy tail
// emitted for PERSON like-count FILLs with the final project and write-back.
// The complete seven-operator match keeps this optimization FILL-only.
class FusedCreatorLikesFillOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan,    OpKind::kEdge,    OpKind::kEdge,
            OpKind::kProject, OpKind::kGroupBy, OpKind::kProject,
            OpKind::kLoadVertex};
  }
};

// Fuses a predicate-free two-hop property propagation FILL with its vertex
// write-back. It is intentionally limited to the exact plan emitted for
// `target.pk, source.property` projections.
class FusedTwoHopVertexPropertyFillOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan,    OpKind::kEdge,    OpKind::kEdge,
            OpKind::kVertex,  OpKind::kProject, OpKind::kLoadVertex};
  }
};

// Fuses the two BI14 reply-count FILLs that also materialize BI15's
// reply-to-post counts. The complete plan match keeps the optimization scoped
// to the four canonical KNOWS properties.
class FusedBiReplyCountsFillOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan,    OpKind::kEdge,    OpKind::kVertex,
            OpKind::kProject, OpKind::kJoin,    OpKind::kProject,
            OpKind::kGroupBy, OpKind::kProject, OpKind::kLoadEdge};
  }
};

// Directly counts the canonical BI14 case2/case3/case4 interactions. These
// plans are emitted as a JOIN with two nested traversal branches, so they need
// a dedicated whole-plan matcher rather than the flat reply-count matcher.
class FusedBiKnowsInteractionFillOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kJoin, OpKind::kProject, OpKind::kGroupBy,
            OpKind::kProject, OpKind::kLoadEdge};
  }
};

class FilteredNeighborCountAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan, OpKind::kEdge, OpKind::kProject,
            OpKind::kGroupBy};
  }
};

class ForkDistinctAggregateOprBuilder : public IOperatorBuilder {
 public:
  explicit ForkDistinctAggregateOprBuilder(bool owner_first = false) : owner_first_(owner_first) {}
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
      const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (owner_first_) { return {OpKind::kEdge, OpKind::kEdge, OpKind::kVertex, OpKind::kProject, OpKind::kGroupBy}; }
    return {OpKind::kEdge, OpKind::kVertex, OpKind::kEdge, OpKind::kProject, OpKind::kGroupBy};
  }
 private:
  bool owner_first_;
};

class FilteredNeighborPairCountOprBuilder : public IOperatorBuilder {
 public:
  explicit FilteredNeighborPairCountOprBuilder(bool rollup = false) : rollup_(rollup) {}
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
      const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (rollup_) { return {OpKind::kEdge, OpKind::kVertex, OpKind::kProject,
        OpKind::kGroupBy, OpKind::kProject, OpKind::kProject, OpKind::kGroupBy}; }
    return {OpKind::kEdge, OpKind::kVertex, OpKind::kProject, OpKind::kGroupBy};
  }
 private:
  bool rollup_;
};

class ThreeHopDistinctFilterOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
      const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kEdge, OpKind::kEdge, OpKind::kEdge, OpKind::kVertex, OpKind::kProject, OpKind::kGroupBy};
  }
};

// Fuse a left-joined two-hop suffix into an exact distinct edge count.
// Reduce a full scan using a selective common-neighbor predicate. The
// original expansion, intersection and select still determine multiplicity.
class FilteredIntersectSeedOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
      const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using K = physical::PhysicalOpr_Operator::OpKindCase;
    return {K::kScan, K::kEdge, K::kIntersect, K::kSelect};
  }
};

class OptionalSuffixDistinctCountOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
                                    const physical::PhysicalPlan&, int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kJoin, OpKind::kProject, OpKind::kGroupBy};
  }
};

class VertexPairRollupOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema, const ContextMeta& ctx_meta,
      const physical::PhysicalPlan& plan, int op_idx) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds() const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kProject, OpKind::kGroupBy, OpKind::kProject,
            OpKind::kProject, OpKind::kProject, OpKind::kGroupBy};
  }
};

class FilteredEdgeSumAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kEdge, OpKind::kVertex, OpKind::kProject, OpKind::kGroupBy};
  }
};

// Fuses the join-driven edge lookup between a bound vertex pair and the
// direction-selected FILL SUM emitted by the selective carrier-pair rewrite:
// JOIN -> PROJECT(CASE start_node) -> GROUP BY(COUNT, SUM).
class PairFillSumAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema&, const ContextMeta&,
                                     const physical::PhysicalPlan&,
                                     int) override;
  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kJoin, OpKind::kProject, OpKind::kGroupBy};
  }
};

// Collapses Scan -> Expand -> Expand -> Project(FILL property) -> GroupBy(SUM)
// into a single occurrence-counting pass. Each surviving message contributes
// its FILL value once per second-hop occurrence, so both the SUM and an
// optional COUNT(*) stay exact under parallel edges.
class TwoHopOccurrenceFillSumOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan, OpKind::kEdge, OpKind::kEdge, OpKind::kProject,
            OpKind::kGroupBy};
  }
};

class OptionalNeighborSumAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kEdge, OpKind::kProject, OpKind::kGroupBy};
  }
};

// Fuses BI13's two consecutive optional creator/likes aggregations. The
// builder deliberately matches the complete seven-operator sequence so a
// superficially similar LEFT JOIN cannot silently acquire BI13 semantics.
class OptionalCreatorLikesAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kJoin,    OpKind::kProject, OpKind::kGroupBy,
            OpKind::kProject, OpKind::kJoin,    OpKind::kProject,
            OpKind::kGroupBy};
  }
};

}  // namespace neug::execution::ops
