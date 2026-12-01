/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "neug/execution/execute/ops/retrieve/group_by.h"

#include <algorithm>
#include <atomic>
#include <omp.h>
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/columns/value_columns.h"

#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/common/operators/retrieve/group_by.h"
#include "neug/execution/common/operators/retrieve/project.h"
#include "neug/execution/execute/ops/retrieve/group_by_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/property/types.h"

namespace neug {

namespace execution {
class OprTimer;

namespace ops {

namespace {

constexpr size_t kParallelGroupByMinRows = 131072;
constexpr size_t kParallelGroupByMinRowsPerWorker = 32768;

size_t parallel_worker_count(
    const ParamsMap& params, size_t row_num,
    const std::vector<std::pair<int, int>>& mappings,
    const std::vector<physical::GroupBy_AggFunc>& aggrs) {
  if (row_num < kParallelGroupByMinRows || mappings.empty()) {
    return 1;
  }

  // Preserve the existing COUNT(DISTINCT vertex) parallel path for regular
  // queries. The broader aggregate coverage is enabled only for FILL, where
  // the extra materialization work amortizes thread setup and has been
  // validated by the index-build workload.
  const bool legacy_count_distinct =
      aggrs.size() == 1 &&
      aggrs.front().aggregate() ==
          physical::GroupBy_AggFunc::COUNT_DISTINCT &&
      aggrs.front().vars_size() == 1 && aggrs.front().vars(0).has_tag() &&
      !aggrs.front().vars(0).has_property();
  const auto fill_parallel =
      params.find(kInternalEnableFillGroupByParallelParam);
  if (!legacy_count_distinct &&
      (fill_parallel == params.end() ||
       !fill_parallel->second.GetValue<bool>())) {
    return 1;
  }

  auto thread_it = params.find(kInternalNumThreadsParam);
  if (thread_it == params.end()) {
    return 1;
  }
  const int32_t requested_threads = thread_it->second.GetValue<int32_t>();
  if (requested_threads <= 1) {
    return 1;
  }
  const size_t max_useful_workers =
      std::max<size_t>(1, row_num / kParallelGroupByMinRowsPerWorker);
  return std::min(static_cast<size_t>(requested_threads), max_useful_workers);
}


// Dense two-vertex COUNT(*) avoids per-group row lists. Only FILL invokes
// this path; optional/multilabel/sparse/large domains use the general executor.
std::optional<Context> dense_vertex_pair_count(
    const Context& ctx, const std::vector<std::pair<int, int>>& mappings,
    const std::vector<physical::GroupBy_AggFunc>& aggrs, size_t workers) {
  if (workers <= 1 || mappings.size() != 2 || aggrs.size() != 1 ||
      aggrs[0].aggregate() != physical::GroupBy_AggFunc::COUNT ||
      aggrs[0].vars_size() != 0 || !aggrs[0].has_alias()) return std::nullopt;
  auto a = std::dynamic_pointer_cast<SLVertexColumn>(ctx.get(mappings[0].first));
  auto b = std::dynamic_pointer_cast<SLVertexColumn>(ctx.get(mappings[1].first));
  if (!a || !b || a->is_optional() || b->is_optional() || !ctx.row_num())
    return std::nullopt;
  const auto& av = a->vertices(); const auto& bv = b->vertices();
  size_t na = 0, nb = 0;
  #pragma omp parallel for num_threads(workers) reduction(max:na,nb)
  for (size_t i = 0; i < av.size(); ++i) {
    na = std::max(na, size_t(av[i]) + 1);
    nb = std::max(nb, size_t(bv[i]) + 1);
  }
  constexpr size_t max_cells = (size_t(2) << 30) / sizeof(int64_t);
  if (!nb || na > max_cells / nb || na * nb > 4 * ctx.row_num())
    return std::nullopt;
  std::vector<int64_t> counts(na * nb, 0);
  #pragma omp parallel for num_threads(workers) schedule(static)
  for (size_t i = 0; i < av.size(); ++i) {
    std::atomic_ref<int64_t>(counts[size_t(av[i]) * nb + bv[i]])
        .fetch_add(1, std::memory_order_relaxed);
  }
  size_t groups = 0;
  #pragma omp parallel for num_threads(workers) reduction(+:groups)
  for (size_t i = 0; i < counts.size(); ++i) groups += counts[i] != 0;
  MSVertexColumnBuilder aa(a->label()), bb(b->label());
  ValueColumnBuilder<int64_t> cc;
  aa.reserve(groups); bb.reserve(groups); cc.reserve(groups);
  aa.start_label(a->label()); bb.start_label(b->label());
  for (size_t i = 0; i < na; ++i) for (size_t j = 0; j < nb; ++j) {
    const auto n = counts[i * nb + j];
    if (n) { aa.push_back_opt(i); bb.push_back_opt(j); cc.push_back_opt(n); }
  }
  Context ret;
  ret.set(mappings[0].second, aa.finish());
  ret.set(mappings[1].second, bb.finish());
  ret.set(aggrs[0].alias().value(), cc.finish());
  return ret;
}

}  // namespace

class GroupByOpr : public IOperator {
 public:
  GroupByOpr(std::vector<std::pair<int, int>>&& mappings,
             std::vector<physical::GroupBy_AggFunc>&& aggrs)
      : mappings_(std::move(mappings)), aggrs_(std::move(aggrs)) {}

  std::string get_operator_name() const override { return "GroupByOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const size_t worker_count =
        parallel_worker_count(params, ctx.row_num(), mappings_, aggrs_);
    if (auto fast = dense_vertex_pair_count(ctx, mappings_, aggrs_, worker_count))
      return std::move(*fast);
    auto key = create_key_func(mappings_, graph, ctx);
    std::vector<ReduceOp> reducers;
    for (auto& aggr : aggrs_) {
      reducers.push_back(create_reduce_op(aggr, graph, ctx));
    }
    auto ret = GroupBy::group_by(std::move(ctx), std::move(key),
                                 std::move(reducers), worker_count);
    if (!ret) {
      return ret;
    }

    return ret;
  }

 private:
  std::vector<std::pair<int, int>> mappings_;
  std::vector<physical::GroupBy_AggFunc> aggrs_;
};

neug::result<OpBuildResultT> GroupByOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  int mappings_num = plan.plan(op_idx).opr().group_by().mappings_size();
  int func_num = plan.plan(op_idx).opr().group_by().functions_size();
  ContextMeta meta;
  int metadata_num = plan.plan(op_idx).meta_data_size();
  if (func_num + mappings_num == metadata_num) {
    for (int i = 0; i < metadata_num; ++i) {
      meta.set(plan.plan(op_idx).meta_data(i).alias(),
               parse_from_ir_data_type(plan.plan(op_idx).meta_data(i).type()));
    }
  } else {
    LOG(FATAL) << "GroupBy metadata number mismatch.";
  }
  auto opr = plan.plan(op_idx).opr().group_by();
  std::vector<std::pair<int, int>> mappings;
  std::vector<physical::GroupBy_AggFunc> reduce_funcs;

  if (!BuildGroupByUtils(opr, mappings, reduce_funcs)) {
    return std::make_pair(nullptr, ContextMeta());
  }

  return std::make_pair(std::make_unique<GroupByOpr>(std::move(mappings),

                                                     std::move(reduce_funcs)),

                        meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
