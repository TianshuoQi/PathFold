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

#include "neug/execution/common/operators/retrieve/scan.h"

#include "neug/execution/expression/special_predicates.h"
#include "neug/utils/result.h"

namespace neug {
namespace execution {

neug::result<Context> Scan::find_vertex_with_oid(Context&& ctx,
                                                 const IStorageInterface& graph,
                                                 label_t label,
                                                 const Property& oid,
                                                 int32_t alias) {
  MSVertexColumnBuilder builder(label);
  vid_t vid;
  if (graph.GetVertexIndex(label, oid, vid)) {
    builder.push_back_opt(vid);
  }
  ctx.set(alias, builder.finish());
  return ctx;
}

struct ScanVertexSPOp {
  template <typename PRED_T>
  static neug::result<Context> eval_with_predicate(
      const PRED_T& pred, const IStorageInterface& graph, Context&& ctx,
      const ScanParams& params, size_t requested_worker_count) {
    return Scan::scan_vertex<PRED_T>(std::move(ctx), graph, params, pred,
                                    requested_worker_count);
  }
};

neug::result<Context> Scan::scan_vertex_with_special_vertex_predicate(
    Context&& ctx, const IStorageInterface& graph, const ScanParams& params,
    const SpecialPredicateConfig& config, const ParamsMap& query_params,
    size_t requested_worker_count) {
  std::set<label_t> expected_labels;
  for (auto label : params.tables) {
    expected_labels.insert(label);
  }
  return dispatch_vertex_predicate<ScanVertexSPOp>(graph, expected_labels,
                                                   config, query_params, graph,
                                                   std::move(ctx), params,
                                                   requested_worker_count);
}

neug::result<Context> Scan::scan_vertex_with_special_vertex_predicates(
    Context&& ctx, const IStorageInterface& graph, const ScanParams& params,
    const std::vector<SpecialPredicateConfig>& configs,
    const ParamsMap& query_params, size_t requested_worker_count) {
  std::set<label_t> expected_labels;
  for (auto label : params.tables) {
    expected_labels.insert(label);
  }
  return dispatch_vertex_predicates<ScanVertexSPOp>(
      graph, expected_labels, configs, query_params, graph, std::move(ctx),
      params, requested_worker_count);
}

}  // namespace execution

}  // namespace neug
