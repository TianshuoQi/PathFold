/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include "neug/execution/execute/operator.h"

namespace neug::execution::ops {

class FillRootPostLookupOprBuilder : public IOperatorBuilder {
 public:
  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    return {OpKind::kPath, OpKind::kVertex};
  }
};

// Fuses the complete BI4 derived-relation build. The canonical plan starts
// from FORUM, walks CONTAINEROF and the REPLYOF tree, groups distinct messages
// by (forum, creator), and finally loads BI4_MESSAGE_COUNT.
class Bi4MessageCountAggregateOprBuilder : public IOperatorBuilder {
 public:
  explicit Bi4MessageCountAggregateOprBuilder(bool message_first)
      : message_first_(message_first) {}

  neug::result<OpBuildResultT> Build(const Schema& schema,
                                     const ContextMeta& ctx_meta,
                                     const physical::PhysicalPlan& plan,
                                     int op_idx) override;

  std::vector<physical::PhysicalOpr_Operator::OpKindCase> GetOpKinds()
      const override {
    using OpKind = physical::PhysicalOpr_Operator::OpKindCase;
    if (message_first_) {
      return {OpKind::kScan,    OpKind::kPath,    OpKind::kVertex,
              OpKind::kEdge,    OpKind::kEdge,    OpKind::kProject,
              OpKind::kGroupBy, OpKind::kProject};
    }
    return {OpKind::kScan,    OpKind::kEdge,    OpKind::kPath,
            OpKind::kVertex,  OpKind::kEdge,    OpKind::kProject,
            OpKind::kGroupBy, OpKind::kProject};
  }

 private:
  bool message_first_;
};

}  // namespace neug::execution::ops
