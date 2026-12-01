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

#include "neug/execution/execute/ops/retrieve/path.h"

#include <array>
#include <cstdlib>
#include <exception>
#include <string_view>
#include <unordered_map>
#include <unordered_set>

#include "neug/execution/common/operators/retrieve/path_expand.h"
#include "neug/execution/common/types/graph_types.h"
#include "neug/execution/expression/predicates.h"
#include "neug/execution/expression/special_predicates.h"
#include "neug/execution/utils/pb_parse_utils.h"

#include "neug/execution/expression/expr.h"
#include "neug/execution/expression/accessors/edge_accessor.h"
#include "neug/compiler/function/neug_call_function.h"
#include "neug/compiler/function/parallel_weighted_shortest_path_function.h"
#include "neug/compiler/main/metadata_registry.h"
#include "neug/compiler/transaction/transaction.h"

namespace neug {
class Schema;

namespace execution {
class OprTimer;

namespace ops {

static bool is_weighted_shortest_procedure_enabled(const ParamsMap& params) {
  auto it = params.find(kInternalEnableWeightedShortestProcedureParam);
  return it != params.end() && it->second.GetValue<bool>();
}

static uint32_t get_execution_thread_count(const ParamsMap& params) {
  auto it = params.find(kInternalNumThreadsParam);
  if (it == params.end()) {
    return 1;
  }
  auto thread_count = it->second.GetValue<int32_t>();
  return thread_count <= 0 ? 1 : static_cast<uint32_t>(thread_count);
}

static function::NeugCallFunction* get_weighted_shortest_path_procedure() {
  auto catalog = main::MetadataRegistry::getCatalog();
  if (catalog == nullptr) {
    return nullptr;
  }
  constexpr auto procedure_name =
      function::ParallelWeightedShortestPathFunction::name;
  if (!catalog->containsFunction(&transaction::DUMMY_TRANSACTION,
                                 procedure_name)) {
    return nullptr;
  }
  function::Function* function = nullptr;
  try {
    function =
        catalog->getFunctionWithSignature(std::string(procedure_name) + "()");
  } catch (const std::exception&) {
    return nullptr;
  }
  auto* call_function = function->ptrCast<function::NeugCallFunction>();
  if (call_function == nullptr || !call_function->execPipelineFunc) {
    return nullptr;
  }
  return call_function;
}

static bool is_shortest_path_with_order_by_limit(
    const physical::PhysicalPlan& plan, int i, int& path_len_alias,
    int& vertex_alias, int& limit_upper) {
  int opr_num = plan.plan_size();
  const auto& opr = plan.plan(i).opr();
  int start_tag = opr.path().start_tag().value();
  // must be any shortest path
  if (opr.path().path_opt() !=
          physical::PathExpand_PathOpt::PathExpand_PathOpt_ANY_SHORTEST ||
      opr.path().result_opt() !=
          physical::PathExpand_ResultOpt::PathExpand_ResultOpt_ALL_V) {
    return false;
  }
  if (i + 5 < opr_num) {
    const auto& get_v_opr = plan.plan(i + 1).opr();
    const auto& select_opr = plan.plan(i + 2).opr();
    const auto& project_opr = plan.plan(i + 3).opr();
    const auto& order_by_opr = plan.plan(i + 5).opr();
    if (!get_v_opr.has_vertex() || !project_opr.has_project() ||
        !order_by_opr.has_order_by()) {
      return false;
    }
    if (get_v_opr.vertex().opt() != physical::GetV::OTHER) {
      return false;
    }

    int path_alias = opr.path().has_alias() ? opr.path().alias().value() : -1;
    int get_v_tag =
        get_v_opr.vertex().has_tag() ? get_v_opr.vertex().tag().value() : -1;
    int get_v_alias = get_v_opr.vertex().has_alias()
                          ? get_v_opr.vertex().alias().value()
                          : -1;
    if (path_alias != get_v_tag && get_v_tag != -1) {
      return false;
    }

    if (!select_opr.has_select()) {
      return false;
    }
    if (!select_opr.select().has_predicate()) {
      return false;
    }
    auto pred = select_opr.select().predicate();
    if (pred.operators_size() != 3) {
      return false;
    }
    if (!pred.operators(0).has_var() ||
        !(pred.operators(1).item_case() == ::common::ExprOpr::kLogical) ||
        pred.operators(1).logical() != ::common::Logical::NE ||
        !pred.operators(2).has_var()) {
      return false;
    }

    if (!pred.operators(0).var().has_tag() ||
        !pred.operators(2).var().has_tag()) {
      return false;
    }
    if (pred.operators(0).var().tag().id() != get_v_alias &&
        pred.operators(2).var().tag().id() != get_v_alias) {
      return false;
    }

    if (pred.operators(0).var().tag().id() != start_tag &&
        pred.operators(2).var().tag().id() != start_tag) {
      return false;
    }

    // only vertex and length(path)
    if (project_opr.project().mappings_size() != 2 ||
        project_opr.project().is_append()) {
      return false;
    }

    auto mapping = project_opr.project().mappings();
    bool flag = false;
    for (const auto& m : mapping) {
      if (m.expr().operators_size() == 1 && m.expr().operators(0).has_var()) {
        auto var = m.expr().operators(0).var();
        if (var.has_property() && var.property().has_len() &&
            var.tag().has_id() && var.tag().id() == path_alias) {
          flag = true;
          path_len_alias = m.alias().value();
        } else {
          vertex_alias = m.alias().value();
        }
      } else {
        vertex_alias = m.alias().value();
      }
    }
    if (!flag) {
      return false;
    }

    // must has order by limit
    if (!order_by_opr.order_by().has_limit()) {
      return false;
    }
    limit_upper = order_by_opr.order_by().limit().upper();
    if (order_by_opr.order_by().pairs_size() < 0) {
      return false;
    }
    if (!order_by_opr.order_by().pairs()[0].has_key()) {
      return false;
    }
    if (!order_by_opr.order_by().pairs()[0].key().has_tag()) {
      return false;
    }
    if (order_by_opr.order_by().pairs()[0].key().tag().id() != path_len_alias) {
      return false;
    }
    if (order_by_opr.order_by().pairs()[0].order() !=
        algebra::OrderBy_OrderingPair_Order::OrderBy_OrderingPair_Order_ASC) {
      return false;
    }
    return true;
  }
  return false;
}

static bool is_all_shortest_path(const physical::PhysicalPlan& plan, int i) {
  int opr_num = plan.plan_size();
  const auto& opr = plan.plan(i).opr();
  if (opr.path().path_opt() !=
      physical::PathExpand_PathOpt::PathExpand_PathOpt_ALL_SHORTEST) {
    return false;
  }

  if (i + 1 < opr_num) {
    const auto& get_v_opr = plan.plan(i + 1).opr();
    if (!get_v_opr.has_vertex()) {
      return false;
    }
    if (get_v_opr.vertex().opt() != physical::GetV::OTHER) {
      return false;
    }

    int path_alias = opr.path().has_alias() ? opr.path().alias().value() : -1;
    int get_v_tag =
        get_v_opr.vertex().has_tag() ? get_v_opr.vertex().tag().value() : -1;
    if (path_alias != get_v_tag && get_v_tag != -1) {
      return false;
    }

    return true;
  }
  return false;
}

static bool is_shortest_path(const physical::PhysicalPlan& plan, int i) {
  int opr_num = plan.plan_size();
  const auto& opr = plan.plan(i).opr();
  // must be any shortest path
  if (opr.path().path_opt() !=
      physical::PathExpand_PathOpt::PathExpand_PathOpt_ANY_SHORTEST) {
    return false;
  }
  if (i + 1 < opr_num) {
    const auto& get_v_opr = plan.plan(i + 1).opr();
    if (!get_v_opr.has_vertex()) {
      return false;
    }
    if (get_v_opr.vertex().opt() != physical::GetV::OTHER) {
      return false;
    }

    int path_alias = opr.path().has_alias() ? opr.path().alias().value() : -1;
    int get_v_tag =
        get_v_opr.vertex().has_tag() ? get_v_opr.vertex().tag().value() : -1;

    if (path_alias != get_v_tag && get_v_tag != -1) {
      return false;
    }

    return true;
  }
  return false;
}

struct OrderByLimitSPOp {
  template <typename PRED_T>
  static neug::result<Context> eval_with_predicate(
      const PRED_T& pred, const IStorageInterface& graph_interface,
      Context&& ctx, const ShortestPathParams& spp, int limit) {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);

    return PathExpand::single_source_shortest_path_with_order_by_length_limit(
        graph, std::move(ctx), spp, pred, limit);
  }
};

class SPOrderByLimitOpr : public IOperator {
 public:
  SPOrderByLimitOpr(const ShortestPathParams& spp, int limit,
                    const SpecialPredicateConfig& config)
      : spp_(spp), limit_(limit), config_(config) {}

  std::string get_operator_name() const override { return "SPOrderByLimitOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    std::set<label_t> expected_labels;
    for (auto label : spp_.labels) {
      expected_labels.insert(label.src_label);
      expected_labels.insert(label.dst_label);
    }
    return dispatch_vertex_predicate<OrderByLimitSPOp>(
        graph, expected_labels, config_, params, graph, std::move(ctx), spp_,
        limit_);
  }

 private:
  ShortestPathParams spp_;
  int limit_;
  SpecialPredicateConfig config_;
};

class SPOrderByLimitWithGPredOpr : public IOperator {
 public:
  SPOrderByLimitWithGPredOpr(const ShortestPathParams& spp, int limit,
                             std::unique_ptr<ExprBase>&& pred)
      : spp_(spp), limit_(limit), pred_(std::move(pred)) {}

  std::string get_operator_name() const override {
    return "SPOrderByLimitWithGPredOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    if (pred_) {
      auto pred = pred_->bind(&graph, params);

      GeneralPred predicate_wrapper(std::move(pred));

      return PathExpand::single_source_shortest_path_with_order_by_length_limit(
          graph, std::move(ctx), spp_, predicate_wrapper, limit_);
    } else {
      return PathExpand::single_source_shortest_path_with_order_by_length_limit(
          graph, std::move(ctx), spp_, [](label_t, vid_t) { return true; },
          limit_);
    }
  }

 private:
  ShortestPathParams spp_;
  int limit_;
  std::unique_ptr<ExprBase> pred_;
};

neug::result<OpBuildResultT> SPOrderByLimitOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& opr = plan.plan(op_idx).opr().path();
  int path_len_alias = -1;
  int vertex_alias = -1;
  int limit_upper = -1;
  if (is_shortest_path_with_order_by_limit(plan, op_idx, path_len_alias,
                                           vertex_alias, limit_upper)) {
    ContextMeta ret_meta = ctx_meta;
    ret_meta.set(vertex_alias, DataType::VERTEX);
    ret_meta.set(path_len_alias, DataType::INT64);
    if (!opr.has_start_tag()) {
      LOG(ERROR) << "Shortest path with order by limit must have start tag";
      return std::make_pair(nullptr, ContextMeta());
    }
    int start_tag = opr.start_tag().value();
    if (opr.is_optional()) {
      LOG(ERROR) << "Currently only support non-optional shortest path with "
                    "order by limit";
      return std::make_pair(nullptr, ContextMeta());
    }
    ShortestPathParams spp;
    spp.start_tag = start_tag;
    spp.dir = parse_direction(opr.base().edge_expand().direction());
    spp.v_alias = vertex_alias;
    spp.alias = path_len_alias;
    spp.hop_lower = opr.hop_range().lower();
    spp.hop_upper = opr.hop_range().upper();
    spp.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
    if (spp.labels.size() != 1) {
      LOG(ERROR) << "only support one label triplet";
      return std::make_pair(nullptr, ContextMeta());
    }
    const auto& get_v_opr = plan.plan(op_idx + 1).opr().vertex();
    const auto& vertex_labels = parse_tables(get_v_opr.params());
    if (get_v_opr.has_params() && get_v_opr.params().has_predicate()) {
      SpecialPredicateConfig sp_config;
      if (is_special_vertex_predicate(schema, vertex_labels,
                                      get_v_opr.params().predicate(),
                                      sp_config)) {
        return std::make_pair(
            std::make_unique<SPOrderByLimitOpr>(spp, limit_upper, sp_config),
            ret_meta);
      }
    }
    std::unique_ptr<ExprBase> pred = nullptr;
    if (get_v_opr.params().has_predicate()) {
      pred = parse_expression(get_v_opr.params().predicate(), ctx_meta,
                              VarType::kVertex);
    }
    return std::make_pair(std::make_unique<SPOrderByLimitWithGPredOpr>(
                              spp, limit_upper, std::move(pred)),
                          ret_meta);

  } else {
    return std::make_pair(nullptr, ContextMeta());
  }
}

class SPSPredOpr : public IOperator {
 public:
  SPSPredOpr(const ShortestPathParams& spp,
             const SpecialPredicateConfig& config)
      : spp_(spp), config_(config) {}

  std::string get_operator_name() const override { return "SPSPredOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return PathExpand::
        single_source_shortest_path_with_special_vertex_predicate(
            graph, std::move(ctx), spp_, config_, params);
  }

 private:
  ShortestPathParams spp_;
  SpecialPredicateConfig config_;
};

class SPGPredOpr : public IOperator {
 public:
  SPGPredOpr(const ShortestPathParams& spp, std::unique_ptr<ExprBase>&& pred)
      : spp_(spp), pred_(std::move(pred)) {}

  std::string get_operator_name() const override { return "SPGPredOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto pred = pred_->bind(&graph, params);
    GeneralPred predicate_wrapper(std::move(pred));

    return PathExpand::single_source_shortest_path(graph, std::move(ctx), spp_,
                                                   predicate_wrapper);
  }

 private:
  ShortestPathParams spp_;
  std::unique_ptr<ExprBase> pred_;
};
class SPWithoutPredOpr : public IOperator {
 public:
  explicit SPWithoutPredOpr(const ShortestPathParams& spp) : spp_(spp) {}

  std::string get_operator_name() const override { return "SPWithoutPredOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return PathExpand::single_source_shortest_path(
        graph, std::move(ctx), spp_, [](label_t, vid_t) { return true; });
  }

 private:
  ShortestPathParams spp_;
};

// Generic oracle implementation: ordinary BFS predecessor DAG, retaining
// every physical parallel edge. This is independent of the bidirectional
// shortest-path implementation used by the normal execution path.
static result<Context> reference_all_shortest(const StorageReadInterface& graph,
                                              Context&& ctx,
                                              const ShortestPathParams& params,
                                              vid_t destination) {
  const auto triplet = params.labels.at(0);
  MSVertexColumnBuilder vertices(triplet.dst_label);
  PathColumnBuilder paths;
  std::vector<size_t> offsets;
  auto input =
      std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.start_tag));
  struct Parent {
    vid_t vertex;
    Direction direction;
    const void* data;
  };
  foreach_vertex(*input, [&](size_t row, label_t label, vid_t start) {
    if (label != triplet.src_label)
      return;
    std::unordered_map<vid_t, int> distance;
    std::unordered_map<vid_t, std::vector<Parent>> parents;
    std::vector<vid_t> queue{start};
    distance[start] = 0;
    int target_depth =
        start == destination ? 0 : std::numeric_limits<int>::max();
    auto outgoing = graph.GetGenericOutgoingGraphView(
        triplet.src_label, triplet.dst_label, triplet.edge_label);
    auto incoming = graph.GetGenericIncomingGraphView(
        triplet.dst_label, triplet.src_label, triplet.edge_label);
    for (size_t at = 0; at < queue.size(); ++at) {
      auto vertex = queue[at];
      int depth = distance.at(vertex);
      if (depth >= target_depth || depth + 1 >= params.hop_upper)
        continue;
      auto visit = [&](auto edges, Direction dir) {
        for (auto e = edges.begin(); e != edges.end(); ++e) {
          auto next = e.get_vertex();
          auto [it, fresh] = distance.emplace(next, depth + 1);
          if (fresh)
            queue.push_back(next);
          if (it->second == depth + 1)
            parents[next].push_back({vertex, dir, e.get_data_ptr()});
          if (next == destination)
            target_depth = depth + 1;
        }
      };
      if (params.dir != Direction::kIn)
        visit(outgoing.get_edges(vertex), Direction::kOut);
      if (params.dir != Direction::kOut)
        visit(incoming.get_edges(vertex), Direction::kIn);
    }
    if (!distance.count(destination) ||
        distance[destination] < params.hop_lower)
      return;
    std::vector<vid_t> reverse_vertices{destination};
    std::vector<std::pair<Direction, const void*>> reverse_edges;
    std::function<void(vid_t)> emit = [&](vid_t vertex) {
      if (vertex == start) {
        auto ids = reverse_vertices;
        std::reverse(ids.begin(), ids.end());
        auto data = reverse_edges;
        std::reverse(data.begin(), data.end());
        paths.push_back_opt(
            Path(triplet.src_label, triplet.edge_label, ids, data));
        vertices.push_back_opt(destination);
        offsets.push_back(row);
        return;
      }
      for (const auto& parent : parents.at(vertex)) {
        reverse_vertices.push_back(parent.vertex);
        reverse_edges.emplace_back(parent.direction, parent.data);
        emit(parent.vertex);
        reverse_vertices.pop_back();
        reverse_edges.pop_back();
      }
    };
    emit(destination);
  });
  ctx.set_with_reshuffle(params.v_alias, vertices.finish(), offsets);
  ctx.set(params.alias, paths.finish());
  return std::move(ctx);
}

class ASPOpr : public IOperator {
 public:
  ASPOpr(const neug::Schema& schema, const physical::PathExpand& opr,
         const physical::PhysicalOpr_MetaData& meta,
         const physical::GetV& get_v_opr, int v_alias) {
    int start_tag = opr.start_tag().value();
    aspp_.start_tag = start_tag;
    aspp_.dir = parse_direction(opr.base().edge_expand().direction());
    aspp_.v_alias = v_alias;
    aspp_.alias = opr.has_alias() ? opr.alias().value() : -1;
    aspp_.hop_lower = opr.hop_range().lower();
    aspp_.hop_upper = opr.hop_range().upper();

    aspp_.labels = parse_label_triplets(meta);
    CHECK(aspp_.labels.size() == 1) << "only support one label triplet";
    CHECK(aspp_.labels[0].src_label == aspp_.labels[0].dst_label)
        << "only support same src and dst label";
    CHECK(is_pk_oid_exact_check(schema, aspp_.labels[0].src_label,
                                get_v_opr.params().predicate()))
        << "ASPOpr only support pk oid exact check";
    expr_opr_ = get_v_opr.params().predicate().operators(2);
  }

  std::string get_operator_name() const override { return "ASPOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    Property oid;
    if (expr_opr_.has_param()) {
      auto name = expr_opr_.param().name();
      auto val = params.at(name).GetValue<int64_t>();
      oid = Property::from_int64(val);
    } else {
      const auto& c = expr_opr_.const_();
      oid = Property::from_int64(c.i64());
    }
    vid_t vid;
    if (!graph.GetVertexIndex(aspp_.labels[0].dst_label, oid, vid)) {
      MSVertexColumnBuilder vertices(aspp_.labels[0].dst_label);
      PathColumnBuilder paths;
      ctx.set_with_reshuffle(aspp_.v_alias, vertices.finish(), {});
      ctx.set(aspp_.alias, paths.finish());
      return std::move(ctx);
    }
    const auto* generic = std::getenv("NEUG_DISABLE_SPECIALIZED_OPERATORS");
    if (generic && std::string_view(generic) == "1")
      return reference_all_shortest(graph, std::move(ctx), aspp_, vid);

    auto v = std::make_pair(aspp_.labels[0].dst_label, vid);
    return PathExpand::all_shortest_paths_with_given_source_and_dest(
        graph, std::move(ctx), aspp_, v);
  }

 private:
  ShortestPathParams aspp_;
  ::common::ExprOpr expr_opr_;
};

class SSSDSPOpr : public IOperator {
 public:
  SSSDSPOpr(const ShortestPathParams& spp, const ::common::ExprOpr& expr_opr)
      : spp_(spp), expr_opr_(expr_opr) {}
  std::string get_operator_name() const override { return "SSSDSPOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    Property vertex = [&]() {
      if (expr_opr_.has_param()) {
        auto name = expr_opr_.param().name();
        auto val = params.at(name).GetValue<int64_t>();
        return Property::from_int64(val);
      } else {
        const auto& c = expr_opr_.const_();
        return Property::from_int64(c.i64());
      }
    }();
    vid_t vid;
    if (!graph.GetVertexIndex(spp_.labels[0].dst_label, vertex, vid)) {
      LOG(ERROR) << "vertex not found" << spp_.labels[0].dst_label << " "
                 << vertex.to_string();
      RETURN_UNSUPPORTED_ERROR(
          "vertex not found" +
          std::to_string(static_cast<int>(spp_.labels[0].dst_label)) + " " +
          vertex.to_string());
    }

    auto v = std::make_pair(spp_.labels[0].dst_label, vid);

    return PathExpand::single_source_single_dest_shortest_path(
        graph, std::move(ctx), spp_, v);
  }

 private:
  ShortestPathParams spp_;
  ::common::ExprOpr expr_opr_;
};
neug::result<OpBuildResultT> SPOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& source_path = plan.plan(op_idx).opr().path();
  if (source_path.base().edge_expand().params().has_predicate())
    return std::make_pair(nullptr, ContextMeta());
  ContextMeta ret_meta = ctx_meta;
  if (is_shortest_path(plan, op_idx)) {
    auto vertex = plan.plan(op_idx + 1).opr().vertex();
    auto path = plan.plan(op_idx).opr().path();
    int v_alias = vertex.has_alias() ? vertex.alias().value() : -1;
    int alias = path.has_alias() ? path.alias().value() : -1;
    ret_meta.set(v_alias, DataType::VERTEX);
    ret_meta.set(alias, DataType::PATH);

    if (!path.has_start_tag()) {
      LOG(ERROR) << "Shortest path must have start tag";
      return std::make_pair(nullptr, ContextMeta());
    }
    int start_tag = path.start_tag().value();
    if (path.is_optional()) {
      LOG(ERROR) << "Currently only support non-optional shortest path";
      return std::make_pair(nullptr, ContextMeta());
    }
    ShortestPathParams spp;
    spp.start_tag = start_tag;
    spp.dir = parse_direction(path.base().edge_expand().direction());
    spp.v_alias = v_alias;
    spp.alias = alias;
    spp.hop_lower = path.hop_range().lower();
    spp.hop_upper = path.hop_range().upper();
    spp.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
    if (spp.labels.size() != 1) {
      LOG(ERROR) << "only support one label triplet";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (spp.labels[0].src_label != spp.labels[0].dst_label) {
      LOG(ERROR) << "only support same src and dst label";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (vertex.has_params() && vertex.params().has_predicate() &&
        is_pk_oid_exact_check(schema, spp.labels[0].src_label,
                              vertex.params().predicate())) {
      return std::make_pair(std::make_unique<SSSDSPOpr>(
                                spp, vertex.params().predicate().operators(2)),
                            ret_meta);
    } else {
      if (vertex.has_params() && vertex.params().has_predicate()) {
        SpecialPredicateConfig sp_config;
        const auto& vertex_labels = parse_tables(vertex.params());
        if (is_special_vertex_predicate(schema, vertex_labels,
                                        vertex.params().predicate(),
                                        sp_config)) {
          return std::make_pair(std::make_unique<SPSPredOpr>(spp, sp_config),
                                ret_meta);
        } else {
          auto pred = parse_expression(vertex.params().predicate(), ctx_meta,
                                       VarType::kVertex);
          return std::make_pair(
              std::make_unique<SPGPredOpr>(spp, std::move(pred)), ret_meta);
        }
      } else {
        return std::make_pair(std::make_unique<SPWithoutPredOpr>(spp),
                              ret_meta);
      }
    }
  } else if (is_all_shortest_path(plan, op_idx)) {
    auto vertex = plan.plan(op_idx + 1).opr().vertex();
    int v_alias = vertex.has_alias() ? vertex.alias().value() : -1;
    const auto& path = plan.plan(op_idx).opr().path();

    int alias = path.has_alias() ? path.alias().value() : -1;
    ret_meta.set(v_alias, DataType::VERTEX);
    ret_meta.set(alias, DataType::PATH);
    if (!path.has_start_tag()) {
      LOG(ERROR) << "Shortest path must have start tag";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (path.is_optional()) {
      LOG(ERROR) << "Currently only support non-optional shortest path";
      return std::make_pair(nullptr, ContextMeta());
    }
    if ((!vertex.has_params()) || (!vertex.params().has_predicate())) {
      LOG(ERROR) << "Currently only support non-optional shortest path without "
                    "predicate";
      return std::make_pair(nullptr, ContextMeta());
    }
    const auto labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
    if (labels.size() != 1 || labels[0].src_label != labels[0].dst_label ||
        !is_pk_oid_exact_check(schema, labels[0].dst_label,
                               vertex.params().predicate()))
      return std::make_pair(nullptr, ContextMeta());
    return std::make_pair(std::make_unique<ASPOpr>(
                              schema, plan.plan(op_idx).opr().path(),
                              plan.plan(op_idx).meta_data(0), vertex, v_alias),
                          ret_meta);
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }
}

class PathExpandVOpr : public IOperator {
 public:
  explicit PathExpandVOpr(const PathExpandParams& pep) : pep_(pep) {}

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return PathExpand::edge_expand_v(graph, std::move(ctx), pep_);
  }
  std::string get_operator_name() const override { return "PathExpandVOpr"; }

 private:
  PathExpandParams pep_;
};

neug::result<OpBuildResultT> PathExpandVOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& opr = plan.plan(op_idx).opr().path();
  const auto& next_opr = plan.plan(op_idx + 1).opr().vertex();
  if (opr.result_opt() ==
          physical::PathExpand_ResultOpt::PathExpand_ResultOpt_END_V &&
      opr.base().edge_expand().expand_opt() ==
          physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX) {
    int alias = -1;
    if (next_opr.has_alias()) {
      alias = next_opr.alias().value();
    }
    ContextMeta ret_meta = ctx_meta;
    ret_meta.set(alias, DataType::VERTEX);
    int start_tag = opr.has_start_tag() ? opr.start_tag().value() : -1;
    if (opr.path_opt() !=
        physical::PathExpand_PathOpt::PathExpand_PathOpt_ARBITRARY) {
      LOG(ERROR) << "Currently only support arbitrary path expand";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (opr.is_optional()) {
      LOG(ERROR) << "Currently only support non-optional path expand without "
                    "predicate";
      return std::make_pair(nullptr, ContextMeta());
    }
    Direction dir = parse_direction(opr.base().edge_expand().direction());
    if (opr.base().edge_expand().is_optional()) {
      LOG(ERROR) << "Currently only support non-optional path expand without "
                    "predicate";
      return std::make_pair(nullptr, ContextMeta());
    }
    const algebra::QueryParams& query_params =
        opr.base().edge_expand().params();
    PathExpandParams pep;
    pep.alias = alias;
    pep.dir = dir;
    pep.hop_lower = opr.hop_range().lower();
    pep.hop_upper = opr.hop_range().upper();
    pep.start_tag = start_tag;
    pep.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
    if (opr.base().edge_expand().expand_opt() !=
        physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX) {
      LOG(ERROR) << "Currently only support vertex expand";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (query_params.has_predicate()) {
      VLOG(1) << "Currently only support non-optional path expand without "
                    "predicate";
      return std::make_pair(nullptr, ContextMeta());
    }

    if (next_opr.has_params() && next_opr.params().has_predicate()) {
      LOG(ERROR) << "Currently only support path expand without vertex "
                    "predicate";
      return std::make_pair(nullptr, ContextMeta());
    }
    if (next_opr.has_params()) {
      std::vector<label_t> vertex_labels = parse_tables(next_opr.params());
      std::unordered_set<label_t> vertex_label_set(vertex_labels.begin(),
                                                   vertex_labels.end());
      // At depth zero any starting vertex can be returned without an edge.
      // Keep GetV's label filter unless every possible label is admitted.
      if (pep.hop_lower == 0 && !vertex_labels.empty() &&
          vertex_label_set.size() < schema.vertex_label_num()) {
        return std::make_pair(nullptr, ContextMeta());
      }
      for (const auto& lt : pep.labels) {
        if ((pep.dir == Direction::kOut || pep.dir == Direction::kBoth) &&
            vertex_label_set.find(lt.dst_label) == vertex_label_set.end()) {
          return std::make_pair(nullptr, ContextMeta());
        }
        if ((pep.dir == Direction::kIn || pep.dir == Direction::kBoth) &&
            vertex_label_set.find(lt.src_label) == vertex_label_set.end()) {
          return std::make_pair(nullptr, ContextMeta());
        }
      }
    }
    return std::make_pair(std::make_unique<PathExpandVOpr>(pep), ret_meta);
  } else {
    return std::make_pair(nullptr, ContextMeta());
  }
}

class PathExpandOpr : public IOperator {
 public:
  explicit PathExpandOpr(PathExpandParams pep) : pep_(pep) {}

  std::string get_operator_name() const override { return "PathExpandOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    return PathExpand::edge_expand_p(graph, std::move(ctx), pep_);
  }

 private:
  PathExpandParams pep_;
};

class PathExpandOprWithPred : public IOperator {
 public:
  PathExpandOprWithPred(PathExpandParams pep, std::unique_ptr<ExprBase> edge_pred,
                        std::unique_ptr<ExprBase> node_pred)
      : pep_(std::move(pep)), edge_pred_(std::move(edge_pred)), node_pred_(std::move(node_pred)) {}

  std::string get_operator_name() const override {
    return "PathExpandOprWithPred";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    auto edge = edge_pred_ ? edge_pred_->bind(&graph, params) : nullptr;
    auto node = node_pred_ ? node_pred_->bind(&graph, params) : nullptr;
    auto accept_edge = [&](const LabelTriplet& label, vid_t src, vid_t dst, const void* data) {
      return !edge || edge->Cast<EdgeExprBase>().eval_edge(label, src, dst, data).IsTrue();
    };
    auto accept_node = [&](label_t label, vid_t vid) {
      return !node || node->Cast<VertexExprBase>().eval_vertex(label, vid).IsTrue();
    };
    if (pep_.opt == PathOpt::kTrail || pep_.opt == PathOpt::kSimple) {
      UniquePathPredicates predicates;
      if (edge) predicates.edge = [&](const EdgeRecord& e) {
        return accept_edge(e.label, e.src, e.dst, e.prop);
      };
      if (node) predicates.intermediate = [&](const VertexRecord& v) {
        return accept_node(v.label_, v.vid_);
      };
      return PathExpand::edge_expand_p_unique(graph, std::move(ctx), pep_, predicates);
    }
    return PathExpand::edge_expand_p_with_pred(graph, std::move(ctx), pep_,
                                               accept_edge, accept_node);
  }

 private:
  PathExpandParams pep_;
  std::unique_ptr<ExprBase> edge_pred_, node_pred_;
};

class AnyWeightedShortestPathOpr : public IOperator {
 public:
  AnyWeightedShortestPathOpr(PathExpandParams pep,
                             std::unique_ptr<ExprBase>&& weight,
                             std::unique_ptr<ExprBase>&& pred)
      : pep_(pep), weight_(std::move(weight)), pred_(std::move(pred)) {}

  std::string get_operator_name() const override {
    return "WeightedShortestPathOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    std::unique_ptr<BindedExprBase> expr, pred_expr;
    {
      ScopedEdgeBindingLabels labels(pep_.labels);
      expr = weight_->bind(&graph, params);
      if (pred_) pred_expr = pred_->bind(&graph, params);
    }
    auto weight_func = [&expr](const LabelTriplet& label, vid_t src, vid_t dst,
                               const void* data_ptr) {
      return expr->Cast<EdgeExprBase>()
          .eval_edge(label, src, dst, data_ptr)
          .GetValue<double>();
    };
    if (pred_) {
      GeneralPred predicate_wrapper(std::move(pred_expr));
      if (is_weighted_shortest_procedure_enabled(params)) {
        auto* procedure = get_weighted_shortest_path_procedure();
        if (procedure != nullptr) {
          function::WeightedShortestPathFuncInput input;
          input.pathParams = pep_;
          input.threadCount = get_execution_thread_count(params);
          input.weightFunc = weight_func;
          input.predicate = [&predicate_wrapper](const LabelTriplet& label,
                                                  vid_t src, vid_t dst,
                                                  const void* data_ptr) {
            return predicate_wrapper(label, src, dst, data_ptr);
          };
          LOG_FIRST_N(INFO, 1)
              << "Using weighted shortest path procedure with "
              << input.threadCount << " threads";
          return procedure->execPipelineFunc(input, graph_interface, params,
                                             std::move(ctx));
        }
        LOG_FIRST_N(INFO, 1)
            << "Weighted shortest path procedure is enabled but unavailable";
      }
      return PathExpand::any_weighted_shortest_path(
          graph, std::move(ctx), pep_, weight_func, predicate_wrapper);
    }
    auto true_pred = [](const LabelTriplet&, vid_t, vid_t, const void*) {
      return true;
    };
    if (is_weighted_shortest_procedure_enabled(params)) {
      auto* procedure = get_weighted_shortest_path_procedure();
      if (procedure != nullptr) {
        function::WeightedShortestPathFuncInput input;
        input.pathParams = pep_;
        input.threadCount = get_execution_thread_count(params);
        input.weightFunc = weight_func;
        input.predicate = true_pred;
        LOG_FIRST_N(INFO, 1)
            << "Using weighted shortest path procedure with "
            << input.threadCount << " threads";
        return procedure->execPipelineFunc(input, graph_interface, params,
                                           std::move(ctx));
      }
      LOG_FIRST_N(INFO, 1)
          << "Weighted shortest path procedure is enabled but unavailable";
    }
    return PathExpand::any_weighted_shortest_path(
        graph, std::move(ctx), pep_, weight_func, true_pred);
  }

 private:
  PathExpandParams pep_;
  std::unique_ptr<ExprBase> weight_;
  std::unique_ptr<ExprBase> pred_;
};

struct WeightedShortestTargetParams {
  PathExpandParams path;
  GetVParams path_end;
  EdgeExpandParams target_edge;
  GetVParams target_vertex;
  bool stop_at_nearest_target = false;
  std::optional<SpecialPredicateConfig> target_string_equality;
  bool can_check_first_step = false;
};

// A first-step probe may run before the target scan, so admit only total,
// repeatable reads of this operator's local scalar properties. In particular,
// do not execute pattern_agg, casts, arithmetic, parameters or arbitrary scalar
// functions speculatively. `has_property` excludes constant-only predicates.
static bool pure_local_property_predicate(const ::common::Expression& expr,
                                         bool& has_property, size_t depth = 0) {
  if (depth > 64 || expr.operators_size() == 0) return false;
  for (const auto& op : expr.operators()) {
    switch (op.item_case()) {
    case ::common::ExprOpr::kVar: {
      const auto& var = op.var();
      if (var.has_tag() || !var.has_property() || !var.property().has_key() ||
          var.property().key().item_case() != ::common::NameOrId::kName ||
          !var.has_node_type() || !var.node_type().has_data_type() ||
          var.node_type().data_type().item_case() != ::common::DataType::kPrimitiveType)
        return false;
      switch (var.node_type().data_type().primitive_type()) {
      case ::common::DT_BOOL:
      case ::common::DT_SIGNED_INT32:
      case ::common::DT_SIGNED_INT64:
      case ::common::DT_UNSIGNED_INT32:
      case ::common::DT_UNSIGNED_INT64:
      case ::common::DT_FLOAT:
      case ::common::DT_DOUBLE: break;
      default: return false;
      }
      has_property = true;
      break;
    }
    case ::common::ExprOpr::kConst:
      switch (op.const_().item_case()) {
      case ::common::Value::kBoolean:
      case ::common::Value::kI32:
      case ::common::Value::kI64:
      case ::common::Value::kU32:
      case ::common::Value::kU64:
      case ::common::Value::kF32:
      case ::common::Value::kF64:
      case ::common::Value::kNone: break;
      default: return false;
      }
      break;
    case ::common::ExprOpr::kLogical:
      switch (op.logical()) {
      case ::common::EQ: case ::common::NE:
      case ::common::LT: case ::common::LE:
      case ::common::GT: case ::common::GE:
      case ::common::AND: case ::common::OR:
      case ::common::NOT: case ::common::ISNULL: break;
      default: return false;
      }
      break;
    case ::common::ExprOpr::kBrace: break;
    case ::common::ExprOpr::kCase:
      for (const auto& arm : op.case_().when_then_expressions())
        if (!pure_local_property_predicate(arm.when_expression(), has_property, depth + 1) ||
            !pure_local_property_predicate(arm.then_result_expression(), has_property, depth + 1))
          return false;
      if (!pure_local_property_predicate(op.case_().else_result_expression(), has_property, depth + 1))
        return false;
      break;
    default: return false;
    }
  }
  return true;
}

template <typename PRED_T>
static bool has_admissible_first_step(const StorageReadInterface& graph,
                                     const PathExpandParams& path, label_t label,
                                     vid_t source, const PRED_T& predicate) {
  for (const auto& triplet : path.labels) {
    if (triplet.src_label == label &&
        (path.dir == Direction::kOut || path.dir == Direction::kBoth)) {
      auto view = graph.GetGenericOutgoingGraphView(
          triplet.src_label, triplet.dst_label, triplet.edge_label);
      auto edges = view.get_edges(source);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge)
        if (predicate(triplet, source, edge.get_vertex(), edge.get_data_ptr())) return true;
    }
    if (triplet.dst_label == label &&
        (path.dir == Direction::kIn || path.dir == Direction::kBoth)) {
      auto view = graph.GetGenericIncomingGraphView(
          triplet.dst_label, triplet.src_label, triplet.edge_label);
      auto edges = view.get_edges(source);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge)
        if (predicate(triplet, edge.get_vertex(), source, edge.get_data_ptr())) return true;
    }
  }
  return false;
}

using TargetCityMap =
    std::unordered_map<VertexRecord, std::vector<VertexRecord>>;

static bool label_allowed(const std::vector<label_t>& labels, label_t label) {
  return labels.empty() ||
         std::find(labels.begin(), labels.end(), label) != labels.end();
}

// Track cost provenance through the complete MIN/COLLECT/UNWIND tail.
// Equality to an unrelated MIN or to itself cannot authorize truncation.
struct MinimumTailValue {
  enum Kind { OTHER, COST, MINIMUM, TUPLE, COLLECTED } kind = OTHER;
  std::vector<MinimumTailValue> fields;
};
using MinimumTailBindings = std::map<int, MinimumTailValue>;
static std::optional<MinimumTailValue> minimum_tail_expression(
    const ::common::Expression& expression, const MinimumTailBindings& bindings,
    int path_alias) {
  if (expression.operators_size() != 1)
    return std::nullopt;
  const auto& op = expression.operators(0);
  if (op.has_var() && op.var().has_tag()) {
    const auto& var = op.var();
    if (!var.has_property()) {
      auto it = bindings.find(var.tag().id());
      return it == bindings.end() ? MinimumTailValue{} : it->second;
    }
    if (var.tag().id() == path_alias &&
        var.property().item_case() == ::common::Property::kKey &&
        var.property().key().name() == "cost")
      return MinimumTailValue{MinimumTailValue::COST, {}};
    return MinimumTailValue{};
  }
  if (op.has_const_())
    return MinimumTailValue{};
  if (op.has_to_tuple()) {
    MinimumTailValue result{MinimumTailValue::TUPLE, {}};
    for (const auto& field : op.to_tuple().fields()) {
      auto value = minimum_tail_expression(field, bindings, path_alias);
      if (!value)
        return std::nullopt;
      result.fields.push_back(std::move(*value));
    }
    return result;
  }
  if (!op.has_scalar_func())
    return std::nullopt;
  const auto& function = op.scalar_func();
  if (function.parameters_size() != 2)
    return std::nullopt;
  auto value =
      minimum_tail_expression(function.parameters(0), bindings, path_alias);
  const auto& argument = function.parameters(1);
  if (!value || argument.operators_size() != 1 ||
      !argument.operators(0).has_const_())
    return std::nullopt;
  const auto& constant = argument.operators(0).const_();
  if (function.unique_name() == "CAST(ANY,STRING)" &&
      constant.item_case() == ::common::Value::kStr) {
    if (constant.str() == "DOUBLE")
      return value;
    if (constant.str() == "INT64" && value->kind == MinimumTailValue::OTHER)
      return value;
  }
  if (function.unique_name() == "LIST_EXTRACT(LIST,INT64)" &&
      value->kind == MinimumTailValue::TUPLE &&
      constant.item_case() == ::common::Value::kI64 && constant.i64() >= 0 &&
      static_cast<size_t>(constant.i64()) < value->fields.size())
    return value->fields[constant.i64()];
  return std::nullopt;
}

static bool has_bi19_global_min_tail(const physical::PhysicalPlan& plan,
                                     int op_idx, int path_alias) {
  if (std::getenv("NEUG_DISABLE_BI19_NEAREST_TARGET") ||
      op_idx + 10 >= plan.plan_size())
    return false;
  MinimumTailBindings bindings;
  auto project = [&](int offset, bool identity_only) {
    const auto& op = plan.plan(op_idx + offset).opr();
    if (!op.has_project())
      return false;
    MinimumTailBindings next =
        op.project().is_append() ? bindings : MinimumTailBindings{};
    for (const auto& mapping : op.project().mappings()) {
      if (!mapping.has_alias())
        return false;
      if (identity_only && (mapping.expr().operators_size() != 1 ||
                            !mapping.expr().operators(0).has_var() ||
                            mapping.expr().operators(0).var().has_property()))
        return false;
      auto value =
          minimum_tail_expression(mapping.expr(), bindings, path_alias);
      if (!value)
        return false;
      next[mapping.alias().value()] = std::move(*value);
    }
    bindings = std::move(next);
    return true;
  };
  if (!project(4, false) || !project(5, false))
    return false;
  const auto& op = plan.plan(op_idx + 6).opr();
  if (!op.has_group_by() || op.group_by().mappings_size() ||
      op.group_by().functions_size() != 2)
    return false;
  MinimumTailBindings grouped;
  bool minimum = false, collected = false;
  for (const auto& function : op.group_by().functions()) {
    if (!function.has_alias() || function.vars_size() != 1 ||
        !function.vars(0).has_tag() || function.vars(0).has_property())
      return false;
    auto value = bindings.find(function.vars(0).tag().id());
    if (value == bindings.end())
      return false;
    if (function.aggregate() == physical::GroupBy::AggFunc::MIN &&
        value->second.kind == MinimumTailValue::COST && !minimum) {
      minimum = true;
      grouped[function.alias().value()] = {MinimumTailValue::MINIMUM, {}};
    } else if (function.aggregate() == physical::GroupBy::AggFunc::TO_LIST &&
               value->second.kind == MinimumTailValue::TUPLE && !collected) {
      collected = true;
      grouped[function.alias().value()] = {MinimumTailValue::COLLECTED,
                                           value->second.fields};
    } else
      return false;
  }
  if (!minimum || !collected)
    return false;
  bindings = std::move(grouped);
  if (!project(7, true))
    return false;
  const auto& unfold_op = plan.plan(op_idx + 8).opr();
  if (!unfold_op.has_unfold() || !unfold_op.unfold().has_alias())
    return false;
  auto list = minimum_tail_expression(unfold_op.unfold().input_expr(), bindings,
                                      path_alias);
  if (!list || list->kind != MinimumTailValue::COLLECTED)
    return false;
  bindings[unfold_op.unfold().alias().value()] = {MinimumTailValue::TUPLE,
                                                  std::move(list->fields)};
  if (!project(9, false))
    return false;
  for (const auto& [alias, value] : bindings)
    if (value.kind == MinimumTailValue::COLLECTED)
      return false;  // The truncated list must not escape.
  const auto& select = plan.plan(op_idx + 10).opr();
  if (!select.has_select())
    return false;
  const auto& predicate = select.select().predicate();
  auto kind = [&](int i) {
    const auto& op = predicate.operators(i);
    if (!op.has_var() || !op.var().has_tag() || op.var().has_property())
      return MinimumTailValue::OTHER;
    auto found = bindings.find(op.var().tag().id());
    return found == bindings.end() ? MinimumTailValue::OTHER
                                   : found->second.kind;
  };
  auto minimum_equality = [&](int offset) {
    const auto& comparison = predicate.operators(offset + 1);
    return comparison.has_logical() &&
           comparison.logical() == ::common::Logical::EQ &&
           ((kind(offset) == MinimumTailValue::COST &&
             kind(offset + 2) == MinimumTailValue::MINIMUM) ||
            (kind(offset + 2) == MinimumTailValue::COST &&
             kind(offset) == MinimumTailValue::MINIMUM));
  };
  if (predicate.operators_size() == 3) return minimum_equality(0);
  // BI19 also rejects the no-interaction sentinel: cost = minimum AND
  // minimum < 1e13. The minimum is unchanged by retaining each source's
  // nearest ties, so a further conjunct cannot require discarded paths.
  // Do not accept OR, NOT, or arbitrary expression shapes here.
  if (predicate.operators_size() == 7 &&
      predicate.operators(3).has_logical() &&
      predicate.operators(3).logical() == ::common::Logical::AND) {
    auto simple_comparison = [&](int offset) {
      const auto& left = predicate.operators(offset);
      const auto& right = predicate.operators(offset + 2);
      const auto& op = predicate.operators(offset + 1);
      return (left.has_var() || left.has_const_()) &&
             (right.has_var() || right.has_const_()) && op.has_logical() &&
             (op.logical() == ::common::Logical::EQ ||
              op.logical() == ::common::Logical::LT ||
              op.logical() == ::common::Logical::LE ||
              op.logical() == ::common::Logical::GT ||
              op.logical() == ::common::Logical::GE);
    };
    return (minimum_equality(0) && simple_comparison(4)) ||
           (minimum_equality(4) && simple_comparison(0));
  }
  return false;
}

template <typename PERSON_PRED_T, typename CITY_PRED_T>
static TargetCityMap build_weighted_shortest_target_city_map(
    const StorageReadInterface& graph,
    const WeightedShortestTargetParams& params,
    const PERSON_PRED_T& person_pred, const CITY_PRED_T& city_pred) {
  TargetCityMap targets;
  // The target city predicate is normally highly selective (BI19 specifies
  // one city id). Start from matching cities and traverse ISLOCATEDIN in
  // reverse instead of scanning every PERSON and probing its outgoing edge.
  for (auto city_label : params.target_vertex.tables) {
    auto cities = graph.GetVertexSet(city_label);
    for (auto city_vid : cities) {
      if (!city_pred(city_label, city_vid)) {
        continue;
      }
      VertexRecord city(city_label, city_vid);
      for (const auto& label_triplet : params.target_edge.labels) {
        if (label_triplet.dst_label == city_label &&
            (params.target_edge.dir == Direction::kOut ||
             params.target_edge.dir == Direction::kBoth)) {
          auto view = graph.GetGenericIncomingGraphView(
              label_triplet.dst_label, label_triplet.src_label,
              label_triplet.edge_label);
          auto edges = view.get_edges(city_vid);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            auto person_vid = it.get_vertex();
            if (label_allowed(params.path_end.tables,
                              label_triplet.src_label) &&
                person_pred(label_triplet.src_label, person_vid)) {
              targets[VertexRecord(label_triplet.src_label, person_vid)]
                  .push_back(city);
            }
          }
        }
        if (label_triplet.src_label == city_label &&
            (params.target_edge.dir == Direction::kIn ||
             params.target_edge.dir == Direction::kBoth)) {
          auto view = graph.GetGenericOutgoingGraphView(
              label_triplet.src_label, label_triplet.dst_label,
              label_triplet.edge_label);
          auto edges = view.get_edges(city_vid);
          for (auto it = edges.begin(); it != edges.end(); ++it) {
            auto person_vid = it.get_vertex();
            if (label_allowed(params.path_end.tables,
                              label_triplet.dst_label) &&
                person_pred(label_triplet.dst_label, person_vid)) {
              targets[VertexRecord(label_triplet.dst_label, person_vid)]
                  .push_back(city);
            }
          }
        }
      }
    }
  }
  return targets;
}

class WeightedShortestTargetOpr : public IOperator {
 public:
  WeightedShortestTargetOpr(WeightedShortestTargetParams params,
                            std::unique_ptr<ExprBase>&& weight,
                            std::unique_ptr<ExprBase>&& path_edge_pred,
                            std::unique_ptr<ExprBase>&& person_pred,
                            std::unique_ptr<ExprBase>&& city_pred)
      : params_(std::move(params)),
        weight_(std::move(weight)),
        path_edge_pred_(std::move(path_edge_pred)),
        person_pred_(std::move(person_pred)),
        city_pred_(std::move(city_pred)) {}

  std::string get_operator_name() const override {
    return "WeightedShortestTargetOpr";
  }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& query_params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    const auto& graph =
        dynamic_cast<const StorageReadInterface&>(graph_interface);
    std::unique_ptr<BindedExprBase> weight_expr, path_edge_expr;
    {
      ScopedEdgeBindingLabels labels(params_.path.labels);
      weight_expr = weight_->bind(&graph, query_params);
      if (path_edge_pred_) path_edge_expr = path_edge_pred_->bind(&graph, query_params);
    }
    auto weight_func = [&weight_expr](const LabelTriplet& label, vid_t src,
                                      vid_t dst, const void* data_ptr) {
      return weight_expr->Cast<EdgeExprBase>()
          .eval_edge(label, src, dst, data_ptr)
          .GetValue<double>();
    };

    auto path_edge_pred = [&path_edge_expr](const LabelTriplet& label,
                                            vid_t src, vid_t dst,
                                            const void* data_ptr) {
      if (!path_edge_expr) {
        return true;
      }
      return path_edge_expr->Cast<EdgeExprBase>()
          .eval_edge(label, src, dst, data_ptr)
          .IsTrue();
    };

    auto person_expr = person_pred_ ? person_pred_->bind(&graph, query_params)
                                    : nullptr;
    auto person_pred = [&person_expr](label_t label, vid_t vid) {
      if (!person_expr) {
        return true;
      }
      return person_expr->Cast<VertexExprBase>().eval_vertex(label, vid).IsTrue();
    };

    auto city_expr = city_pred_ ? city_pred_->bind(&graph, query_params)
                                : nullptr;
    std::shared_ptr<StorageReadInterface::vertex_column_t<std::string_view>> target_names;
    std::string_view target_name;
    if (params_.target_string_equality) {
      const auto& config = *params_.target_string_equality;
      target_names = std::dynamic_pointer_cast<StorageReadInterface::vertex_column_t<std::string_view>>(
          graph.GetVertexPropColumn(params_.target_vertex.tables.front(), config.property_name));
      target_name = StringValue::Get(*config.constant_value);
      if (target_names) VLOG(2) << "Weighted target scan uses typed string equality";
    }
    auto city_pred = [&city_expr, &target_names, target_name](label_t label, vid_t vid) {
      if (target_names) return target_names->get_view(vid) == target_name;
      if (!city_expr) {
        return true;
      }
      return city_expr->Cast<VertexExprBase>().eval_vertex(label, vid).IsTrue();
    };

    auto col = ctx.get(params_.path.start_tag);
    auto& input_vertex_list = *std::dynamic_pointer_cast<IVertexColumn>(col);
    struct SourceVertex {
      size_t row_index;
      label_t label;
      vid_t vid;
    };
    std::vector<SourceVertex> sources;
    foreach_vertex(input_vertex_list,
                   [&](size_t index, label_t label, vid_t v) {
                     sources.push_back({index, label, v});
                   });

    // All expression binds above still run, including their validation. With
    // a positive lower hop bound, an input without an admissible first edge
    // cannot produce any result, regardless of which company vertices match.
    const bool no_first_step = params_.can_check_first_step &&
        std::none_of(sources.begin(), sources.end(), [&](const auto& source) {
          return has_admissible_first_step(graph, params_.path, source.label,
                                           source.vid, path_edge_pred);
        });
    TargetCityMap target_cities;
    if (!no_first_step)
      target_cities = build_weighted_shortest_target_city_map(graph, params_, person_pred, city_pred);
    else
      VLOG(2) << "Weighted target scan skipped: no admissible first step";
    std::unordered_set<VertexRecord> targets;
    targets.reserve(target_cities.size());
    for (const auto& entry : target_cities) targets.insert(entry.first);

    std::vector<std::vector<Path>> paths_by_source(sources.size());
    auto workers = std::min<size_t>(
        std::max<uint32_t>(1, get_execution_thread_count(query_params)),
        std::max<size_t>(sources.size(), 1));
    if (!sources.empty() && !targets.empty() && workers > 1) {
      std::atomic_size_t next_source{0};
      std::vector<std::thread> threads;
      threads.reserve(workers);
      for (size_t worker = 0; worker < workers; ++worker) {
        threads.emplace_back([&]() {
          while (true) {
            auto source_idx = next_source.fetch_add(1);
            if (source_idx >= sources.size()) {
              break;
            }
            const auto& source = sources[source_idx];
            paths_by_source[source_idx] =
                PathExpand::weighted_shortest_paths_from_source_to_targets(
                    graph, params_.path, weight_func, path_edge_pred,
                    source.label, source.vid, targets,
                    params_.stop_at_nearest_target);
          }
        });
      }
      for (auto& thread : threads) {
        thread.join();
      }
    } else {
      for (size_t source_idx = 0; source_idx < sources.size(); ++source_idx) {
        const auto& source = sources[source_idx];
        paths_by_source[source_idx] =
            PathExpand::weighted_shortest_paths_from_source_to_targets(
                graph, params_.path, weight_func, path_edge_pred, source.label,
                source.vid, targets, params_.stop_at_nearest_target);
      }
    }

    PathColumnBuilder path_builder;
    MLVertexColumnBuilder person_builder;
    MLVertexColumnBuilder city_builder;
    std::vector<size_t> shuffle_offset;
    for (size_t source_idx = 0; source_idx < sources.size(); ++source_idx) {
      for (const auto& path : paths_by_source[source_idx]) {
        auto person = path.end_node();
        auto city_it = target_cities.find(person);
        if (city_it == target_cities.end()) {
          continue;
        }
        for (const auto& city : city_it->second) {
          path_builder.push_back_opt(path);
          person_builder.push_back_vertex(person);
          city_builder.push_back_vertex(city);
          shuffle_offset.push_back(sources[source_idx].row_index);
        }
      }
    }
    ctx.set_with_reshuffle(params_.path.alias, path_builder.finish(),
                           shuffle_offset);
    ctx.set(params_.path_end.alias, person_builder.finish());
    ctx.set(params_.target_vertex.alias, city_builder.finish());
    return ctx;
  }

 private:
  WeightedShortestTargetParams params_;
  std::unique_ptr<ExprBase> weight_;
  std::unique_ptr<ExprBase> path_edge_pred_;
  std::unique_ptr<ExprBase> person_pred_;
  std::unique_ptr<ExprBase> city_pred_;
};

neug::result<OpBuildResultT> WeightedShortestTargetOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& path_opr = plan.plan(op_idx).opr().path();
  if (parse_path_opt(path_opr.path_opt()) != PathOpt::kAnyWeightedShortest ||
      path_opr.is_optional() || !path_opr.has_alias() ||
      !path_opr.has_start_tag() || !path_opr.has_extra_info()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& path_end_opr = plan.plan(op_idx + 1).opr().vertex();
  const auto& target_edge_opr = plan.plan(op_idx + 2).opr().edge();
  const auto& target_vertex_opr = plan.plan(op_idx + 3).opr().vertex();

  int path_alias = path_opr.alias().value();
  int path_end_tag =
      path_end_opr.has_tag() ? path_end_opr.tag().value() : -1;
  if (path_end_tag != -1 && path_end_tag != path_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if (!path_end_opr.has_alias() || !target_vertex_opr.has_alias()) {
    return std::make_pair(nullptr, ContextMeta());
  }
  int person_alias = path_end_opr.alias().value();
  int target_edge_v_tag =
      target_edge_opr.has_v_tag() ? target_edge_opr.v_tag().value() : -1;
  if (target_edge_v_tag != person_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }
  bool target_edge_outputs_edge =
      target_edge_opr.expand_opt() ==
      physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_EDGE;
  bool target_edge_outputs_vertex =
      target_edge_opr.expand_opt() ==
      physical::EdgeExpand_ExpandOpt::EdgeExpand_ExpandOpt_VERTEX;
  int target_edge_alias =
      target_edge_opr.has_alias() ? target_edge_opr.alias().value() : -1;
  if ((!target_edge_outputs_edge && !target_edge_outputs_vertex) ||
      target_edge_opr.is_optional() || target_edge_alias != -1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  int target_vertex_tag =
      target_vertex_opr.has_tag() ? target_vertex_opr.tag().value() : -1;
  if (target_vertex_tag != -1 && target_vertex_tag != target_edge_alias) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if (target_edge_opr.params().has_predicate()) {
    return std::make_pair(nullptr, ContextMeta());
  }

  WeightedShortestTargetParams params;
  params.path.alias = path_alias;
  params.path.dir = parse_direction(path_opr.base().edge_expand().direction());
  params.path.hop_lower = path_opr.hop_range().lower();
  params.path.hop_upper = path_opr.hop_range().upper();
  params.path.start_tag = path_opr.start_tag().value();
  params.path.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
  params.path.opt = PathOpt::kAnyWeightedShortest;
  params.stop_at_nearest_target =
      has_bi19_global_min_tail(plan, op_idx, path_alias);
  if (params.stop_at_nearest_target) {
    VLOG(1) << "BI19 global MIN tail detected; weighted shortest path will "
               "stop after all nearest equal-cost targets are settled";
  }

  params.path_end.alias = person_alias;
  params.path_end.tag = path_end_tag;
  params.path_end.opt = parse_opt(path_end_opr.opt());
  params.path_end.tables = parse_tables(path_end_opr.params());

  params.target_edge.alias = target_edge_alias;
  params.target_edge.v_tag = person_alias;
  params.target_edge.dir = parse_direction(target_edge_opr.direction());
  params.target_edge.is_optional = target_edge_opr.is_optional();
  params.target_edge.labels =
      parse_label_triplets(plan.plan(op_idx + 2).meta_data(0));

  params.target_vertex.alias = target_vertex_opr.alias().value();
  params.target_vertex.tag = target_vertex_tag;
  params.target_vertex.opt = parse_opt(target_vertex_opr.opt());
  params.target_vertex.tables = parse_tables(target_vertex_opr.params());

  auto weight = parse_expression(path_opr.extra_info().weight_expr(), ctx_meta,
                                 VarType::kEdge);
  std::unique_ptr<ExprBase> path_edge_pred = nullptr;
  const auto& path_edge_params = path_opr.base().edge_expand().params();
  if (path_edge_params.has_predicate()) {
    path_edge_pred = parse_expression(path_edge_params.predicate(), ctx_meta,
                                      VarType::kEdge);
  }
  std::unique_ptr<ExprBase> person_pred = nullptr;
  if (path_end_opr.params().has_predicate()) {
    person_pred = parse_expression(path_end_opr.params().predicate(), ctx_meta,
                                   VarType::kVertex);
  }
  std::unique_ptr<ExprBase> city_pred = nullptr;
  if (target_vertex_opr.params().has_predicate()) {
    city_pred = parse_expression(target_vertex_opr.params().predicate(),
                                 ctx_meta, VarType::kVertex);
    SpecialPredicateConfig config;
    if (is_special_vertex_predicate(schema, params.target_vertex.tables,
            target_vertex_opr.params().predicate(), config) &&
        config.ptype == SPPredicateType::kPropertyEQ &&
        config.param_type == DataTypeId::kVarchar && config.constant_value &&
        !config.constant_value->IsNull() && !StringValue::Get(*config.constant_value).empty()) {
      // Reuse the existing single-label, non-PK literal-string proof. A
      // nonempty literal cannot match a missing string's empty storage view.
      // Parameters, empty strings and compound predicates keep generic Eval.
      params.target_string_equality = std::move(config);
    }
  }

  bool has_edge_property = false, has_person_property = false;
  params.can_check_first_step = params.path.hop_lower > 0 &&
      params.target_string_equality.has_value() && path_edge_params.has_predicate() &&
      pure_local_property_predicate(path_edge_params.predicate(), has_edge_property) &&
      has_edge_property &&
      (!path_end_opr.params().has_predicate() ||
       pure_local_property_predicate(path_end_opr.params().predicate(), has_person_property));

  ContextMeta ret_meta = ctx_meta;
  ret_meta.set(params.path.alias, DataType::PATH);
  ret_meta.set(params.path_end.alias, DataType::VERTEX);
  ret_meta.set(params.target_vertex.alias, DataType::VERTEX);
  return std::make_pair(
      std::make_unique<WeightedShortestTargetOpr>(
          std::move(params), std::move(weight), std::move(path_edge_pred),
          std::move(person_pred), std::move(city_pred)),
      ret_meta);
}

neug::result<OpBuildResultT> PathExpandOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  const auto& opr = plan.plan(op_idx).opr().path();
  int alias = -1;
  if (opr.has_alias()) {
    alias = opr.alias().value();
  }
  ContextMeta ret_meta = ctx_meta;
  ret_meta.set(alias, DataType::PATH);
  int start_tag = opr.has_start_tag() ? opr.start_tag().value() : -1;

  if (opr.is_optional()) {
    LOG(ERROR) << "Currently only support non-optional path expand without "
                  "predicate";
    return std::make_pair(nullptr, ContextMeta());
  }

  Direction dir = parse_direction(opr.base().edge_expand().direction());
  if (opr.base().edge_expand().is_optional()) {
    LOG(ERROR) << "Currently only support non-optional path expand without "
                  "predicate";
    return std::make_pair(nullptr, ContextMeta());
  }
  const algebra::QueryParams& query_params = opr.base().edge_expand().params();
  PathExpandParams pep;
  pep.alias = alias;
  pep.dir = dir;
  pep.hop_lower = opr.hop_range().lower();
  pep.hop_upper = opr.hop_range().upper();
  pep.start_tag = start_tag;
  pep.labels = parse_label_triplets(plan.plan(op_idx).meta_data(0));
  pep.opt = parse_path_opt(opr.path_opt());
  if (pep.opt == PathOpt::kAnyWeightedShortest) {
    auto prop = parse_expression(opr.extra_info().weight_expr(), ctx_meta,
                                 VarType::kEdge);
    std::unique_ptr<ExprBase> pred = nullptr;
    if (query_params.has_predicate()) {
      pred = parse_expression(query_params.predicate(), ctx_meta,
                              VarType::kEdge);
    }
    return std::make_pair(std::make_unique<AnyWeightedShortestPathOpr>(
                              pep, std::move(prop), std::move(pred)),
                          ret_meta);
  }

  const auto& vertex_params = opr.base().get_v().params();
  const bool filter_inner_nodes = vertex_params.has_predicate() &&
      (pep.opt == PathOpt::kArbitrary || pep.opt == PathOpt::kTrail || pep.opt == PathOpt::kSimple);
  if (query_params.has_predicate() || filter_inner_nodes) {
    auto edge = query_params.has_predicate()
        ? parse_expression(query_params.predicate(), ctx_meta, VarType::kEdge) : nullptr;
    auto node = filter_inner_nodes
        ? parse_expression(vertex_params.predicate(), ctx_meta, VarType::kVertex) : nullptr;
    return std::make_pair(
        std::make_unique<PathExpandOprWithPred>(pep, std::move(edge), std::move(node)), ret_meta);
  }
  return std::make_pair(std::make_unique<PathExpandOpr>(pep), ret_meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
