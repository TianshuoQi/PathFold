/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include <vector>

#include "neug/execution/execute/operator.h"

namespace neug::execution::ops {

class VariadicRelBuildOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kScan, OpKind::kPath, OpKind::kVertex, OpKind::kProject,
            OpKind::kDedup};
  }
};

}  // namespace neug::execution::ops
