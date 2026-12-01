/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include "neug/execution/execute/operator.h"

namespace neug::execution::ops {

class DeltaCreatorLikesByLikesOprBuilder : public IOperatorBuilder {
 public:
  explicit DeltaCreatorLikesByLikesOprBuilder(bool has_get_v)
      : has_get_v_(has_get_v) {}

  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (has_get_v_) {
      return {OpKind::kMaintenanceEventInput, OpKind::kEdge, OpKind::kVertex,
              OpKind::kProject, OpKind::kSink, OpKind::kProject,
              OpKind::kGroupBy};
    }
    return {OpKind::kMaintenanceEventInput, OpKind::kEdge, OpKind::kProject,
            OpKind::kSink, OpKind::kProject, OpKind::kGroupBy};
  }

 private:
  bool has_get_v_;
};

class DeltaCreatorLikesByCreatorOprBuilder : public IOperatorBuilder {
 public:
  explicit DeltaCreatorLikesByCreatorOprBuilder(bool has_get_v)
      : has_get_v_(has_get_v) {}

  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (has_get_v_) {
      return {OpKind::kMaintenanceEventInput, OpKind::kEdge, OpKind::kVertex,
              OpKind::kProject, OpKind::kSink, OpKind::kProject,
              OpKind::kGroupBy};
    }
    return {OpKind::kMaintenanceEventInput, OpKind::kEdge, OpKind::kProject,
            OpKind::kSink, OpKind::kProject, OpKind::kGroupBy};
  }

 private:
  bool has_get_v_;
};

class DeltaDegreeAggregateOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kMaintenanceEventInput, OpKind::kProject,
            OpKind::kGroupBy};
  }
};

class MaintenanceEventInputOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kMaintenanceEventInput};
  }
};

}  // namespace neug::execution::ops
