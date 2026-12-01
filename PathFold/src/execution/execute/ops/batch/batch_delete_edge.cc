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

#include "neug/execution/execute/ops/batch/batch_delete_edge.h"
#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/edge_identity.h"

#include <map>
#include <string_view>

namespace neug {
namespace execution {
namespace ops {
class BatchDeleteEdgeOpr : public IOperator {
 public:
  BatchDeleteEdgeOpr(
      const std::vector<std::vector<std::tuple<label_t, label_t, label_t>>>&
          edge_triplets,
      const std::vector<int32_t> edge_bindings)
      : edge_triplets_(edge_triplets), edge_bindings_(edge_bindings) {}

  std::string get_operator_name() const override {
    return "BatchDeleteEdgeOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph, const ParamsMap& params,
                             Context&& ctx, OprTimer* timer) override;

 private:
  std::vector<std::vector<std::tuple<label_t, label_t, label_t>>>
      edge_triplets_;
  std::vector<int32_t> edge_bindings_;
};

neug::result<Context> BatchDeleteEdgeOpr::Eval(
    IStorageInterface& graph_interface, const ParamsMap& params, Context&& ctx,
    OprTimer* timer) {
  auto& graph = dynamic_cast<StorageUpdateInterface&>(graph_interface);
  CanonicalEdgeIdentityResolver identities(graph);
  // Resolve and deduplicate every binding while the graph is still unchanged.
  // A relationship may appear in several rows, directions, or DELETE aliases.
  std::map<LabelTriplet, std::map<std::pair<vid_t, int32_t>, EdgeRecord>> selected;
  size_t binding_size = edge_bindings_.size();
  for (size_t i = 0; i < binding_size; i++) {
    int32_t alias = edge_bindings_[i];
    auto edge_column = std::dynamic_pointer_cast<IEdgeColumn>(ctx.get(alias));
    for (size_t j = 0; j < edge_column->size(); j++) {
      if (!edge_column->has_value(j)) continue;
      auto edge = edge_column->get_edge(j);
      identities.complete_offsets(edge);
      selected[edge.label].try_emplace({edge.src, edge.oe_offset}, edge);
    }
  }
  for (const auto& [label, edges] : selected) {
    std::vector<std::pair<vid_t, int32_t>> oe_edges, ie_edges;
    for (const auto& [identity, edge] : edges) {
      oe_edges.emplace_back(edge.src, edge.oe_offset);
      ie_edges.emplace_back(edge.dst, edge.ie_offset);
    }
    RETURN_STATUS_ERROR_IF_NOT_OK(graph.BatchDeleteEdges(
        label.src_label, label.dst_label, label.edge_label, oe_edges, ie_edges));
  }
  ctx.reshuffle({});
  return neug::result<Context>(std::move(ctx));
}

neug::result<OpBuildResultT> BatchDeleteEdgeOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta meta = ctx_meta;
  const auto& opr = plan.plan(op_idx).opr().delete_edge();
  std::vector<std::vector<std::tuple<label_t, label_t, label_t>>> edge_types;
  std::vector<int32_t> edge_bindings;
  for (auto& edge_binding : opr.edge_binding()) {
    std::vector<std::tuple<label_t, label_t, label_t>> edge_type;
    edge_bindings.emplace_back(edge_binding.tag().id());
    for (auto& graph_data_type :
         edge_binding.node_type().graph_type().graph_data_type()) {
      edge_type.emplace_back(std::make_tuple(
          static_cast<label_t>(graph_data_type.label().src_label().value()),
          static_cast<label_t>(graph_data_type.label().dst_label().value()),
          static_cast<label_t>(graph_data_type.label().label())));
    }
    edge_types.emplace_back(edge_type);
  }

  CHECK(edge_types.size() == edge_bindings.size());
  return std::make_pair(
      std::make_unique<BatchDeleteEdgeOpr>(edge_types, edge_bindings), meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
