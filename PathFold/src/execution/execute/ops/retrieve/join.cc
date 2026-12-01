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

#include "neug/execution/execute/ops/retrieve/join.h"

#include <glog/logging.h>
#include <omp.h>
#include <atomic>
#include <algorithm>
#include <limits>
#include <chrono>
#include "neug/execution/common/columns/vertex_columns.h"

#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/join.h"
#include "neug/execution/common/operators/retrieve/intersect.h"
#include "neug/execution/common/types/graph_types.h"
#include "neug/execution/execute/pipeline.h"
#include "neug/execution/execute/plan_parser.h"
#include "neug/execution/utils/params.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/likely.h"

namespace neug {
class Schema;

namespace execution {
class OprTimer;

namespace ops {

std::optional<IntersectVertexDomain> collect_join_intersect_domain(
    const Context& left, int key, label_t label) {
  if (left.row_num() > 4096 || !left.exist(key)) return std::nullopt;
  const auto column = std::dynamic_pointer_cast<IVertexColumn>(left.get(key));
  if (!column || column->is_optional()) return std::nullopt;
  IntersectVertexDomain result{label, {}};
  result.vertices.reserve(column->size());
  for (size_t i = 0; i < column->size(); ++i) {
    const auto vertex = column->get_vertex(i);
    if (vertex.label_ != label) return std::nullopt;
    result.vertices.emplace(vertex.vid_);
  }
  return result;
}

std::optional<JoinIntersectDomainPlan> match_join_intersect_domain(
    const physical::Join& join) {
  if (join.join_kind() != physical::Join_JoinKind_INNER ||
      join.left_keys_size() != join.right_keys_size() ||
      join.right_plan().plan_size() < 2) return std::nullopt;
  const auto& last = join.right_plan().plan(join.right_plan().plan_size() - 1);
  if (!last.opr().has_intersect()) return std::nullopt;
  const auto& intersect = last.opr().intersect();
  if (intersect.sub_plans_size() != 2) return std::nullopt;
  JoinIntersectDomainPlan result;
  result.output_key = intersect.key();
  bool key_found = false;
  for (int i = 0; i < join.right_keys_size(); ++i) {
    const auto& right = join.right_keys(i);
    const auto& left = join.left_keys(i);
    if (right.has_tag() && right.tag().id() == result.output_key &&
        !right.has_property() && left.has_tag() && !left.has_property()) {
      result.left_key = left.tag().id();
      key_found = true;
      break;
    }
  }
  if (!key_found) return std::nullopt;
  for (int i = 0; i < 2; ++i) {
    const auto& branch = intersect.sub_plans(i);
    // An EDGE + GET_V branch can retain edge identities. Admit only the
    // one-operation vertex expand shape, exactly as IntersectOprBuilder does.
    if (branch.plan_size() != 1 || !branch.plan(0).opr().has_edge() ||
        branch.plan(0).meta_data_size() != 1) return std::nullopt;
    const auto& edge = branch.plan(0).opr().edge();
    if (edge.expand_opt() != physical::EdgeExpand_ExpandOpt_VERTEX ||
        edge.is_optional() || !edge.has_v_tag() || !edge.has_alias() ||
        edge.alias().value() != result.output_key ||
        (edge.has_params() && edge.params().has_predicate())) return std::nullopt;
    auto& params = result.edges[i];
    params.labels = parse_label_triplets(branch.plan(0).meta_data(0));
    params.dir = parse_direction(edge.direction());
    if (params.labels.size() != 1 || params.dir == Direction::kBoth)
      return std::nullopt;
    params.v_tag = edge.v_tag().value();
    params.alias = result.output_key;
    params.is_optional = false;
    const auto label = params.dir == Direction::kOut
        ? params.labels[0].dst_label : params.labels[0].src_label;
    if (i == 0) result.label = label;
    else if (result.label != label) return std::nullopt;
  }
  return result;
}

std::optional<std::vector<vid_t>> collect_join_scan_domain(
    const Context& left, int key, label_t label) {
  if (!left.exist(key)) return std::nullopt;
  const auto column = std::dynamic_pointer_cast<IVertexColumn>(left.get(key));
  if (!column || column->is_optional()) return std::nullopt;
  phmap::flat_hash_set<vid_t> seen;
  seen.reserve(std::min<size_t>(column->size(), 4096));
  for (size_t i = 0; i < column->size(); ++i) {
    const auto vertex = column->get_vertex(i);
    if (vertex.label_ != label) return std::nullopt;
    seen.insert(vertex.vid_);
    if (seen.size() > 4096) return std::nullopt;
  }
  std::vector<vid_t> domain(seen.begin(), seen.end());
  std::sort(domain.begin(), domain.end());
  return domain;
}

std::optional<JoinScanDomainPlan> match_join_scan_domain(
    const physical::Join& join) {
  if ((join.join_kind() != physical::Join_JoinKind_INNER &&
       join.join_kind() != physical::Join_JoinKind_LEFT_OUTER) ||
      join.left_keys_size() != join.right_keys_size() ||
      join.right_plan().plan_size() != 3) return std::nullopt;
  const auto& plan = join.right_plan();
  if (!plan.plan(0).opr().has_scan() || !plan.plan(1).opr().has_edge() ||
      !plan.plan(2).opr().has_vertex()) return std::nullopt;
  const auto pure = [](const algebra::QueryParams& params) {
    return !params.has_predicate() && !params.has_limit() &&
        params.extra().empty() &&
        (params.sample_ratio() == 0.0 || params.sample_ratio() == 1.0);
  };
  const auto& scan = plan.plan(0).opr().scan();
  if (scan.scan_opt() != physical::Scan::VERTEX || !scan.has_alias() ||
      scan.is_count_only() || scan.has_idx_predicate() || !scan.has_params() ||
      scan.params().tables_size() != 1 || !pure(scan.params()) ||
      scan.params().tables(0).item_case() != common::NameOrId::kId)
    return std::nullopt;
  const int alias = scan.alias().value();
  const auto label = scan.params().tables(0).id();
  if (alias < 0 || label < 0 || label > std::numeric_limits<label_t>::max())
    return std::nullopt;
  const auto& edge = plan.plan(1).opr().edge();
  const auto& vertex = plan.plan(2).opr().vertex();
  const int edge_alias = edge.has_alias() ? edge.alias().value() : -1;
  if (!edge.has_v_tag() || edge.v_tag().value() != alias ||
      edge.expand_opt() != physical::EdgeExpand_ExpandOpt_EDGE ||
      edge.is_optional() || edge_alias == alias || !pure(edge.params()) ||
      (vertex.has_tag() && vertex.tag().value() != -1 &&
       vertex.tag().value() != edge_alias) || !vertex.has_alias() ||
      vertex.alias().value() == alias || vertex.alias().value() == edge_alias ||
      !pure(vertex.params()) ||
      (vertex.opt() != physical::GetV::START &&
       vertex.opt() != physical::GetV::END &&
       vertex.opt() != physical::GetV::OTHER)) return std::nullopt;
  for (int i = 0; i < join.right_keys_size(); ++i) {
    const auto& right = join.right_keys(i);
    const auto& left = join.left_keys(i);
    if (right.has_tag() && right.tag().item_case() == common::NameOrId::kId &&
        right.tag().id() == alias && !right.has_property() && left.has_tag() &&
        left.tag().item_case() == common::NameOrId::kId && !left.has_property())
      return JoinScanDomainPlan{left.tag().id(), alias, static_cast<label_t>(label)};
  }
  return std::nullopt;
}

namespace {
std::optional<Context> fill_vertex_pair_semi_join(
    Context& left, const Context& right, const JoinParams& p,
    const ParamsMap& params) {
  if ((p.join_type != JoinKind::kAntiJoin && p.join_type != JoinKind::kSemiJoin) ||
      p.left_columns.size() != 2 || p.right_columns.size() != 2 ||
      left.row_num() < 131072) return std::nullopt;
  const auto enabled = params.find(kInternalEnableFillGroupByParallelParam);
  const auto thread = params.find(kInternalNumThreadsParam);
  if (enabled == params.end() || !enabled->second.GetValue<bool>() ||
      thread == params.end() || thread->second.GetValue<int32_t>() <= 1)
    return std::nullopt;
  const size_t workers = std::min<size_t>(thread->second.GetValue<int32_t>(),
                                         left.row_num() / 32768);
  std::shared_ptr<SLVertexColumn> l[2], r[2];
  size_t domain[2] = {0,0};
  for (int k = 0; k < 2; ++k) {
    l[k] = std::dynamic_pointer_cast<SLVertexColumn>(left.get(p.left_columns[k]));
    r[k] = std::dynamic_pointer_cast<SLVertexColumn>(right.get(p.right_columns[k]));
    if (!l[k] || !r[k] || l[k]->is_optional() || r[k]->is_optional() ||
        l[k]->label() != r[k]->label()) return std::nullopt;
    for (const auto v : r[k]->vertices()) domain[k] = std::max(domain[k],size_t(v)+1);
  }
  const int root = domain[0] >= domain[1] ? 0 : 1;
  const size_t n = domain[root];
  if (n > (size_t(1) << 27) || n > 4 * std::max<size_t>(1,right.row_num()))
    return std::nullopt;
  const auto& roots = r[root]->vertices();
  const auto& values = r[1-root]->vertices();
  std::vector<size_t> offsets(n+1,0);
  for (const auto v : roots) ++offsets[v+1];
  for (size_t i = 1; i <= n; ++i) offsets[i] += offsets[i-1];
  std::vector<size_t> cursor(offsets.begin(), offsets.end()-1);
  std::vector<vid_t> adjacency(roots.size());
  for (size_t i = 0; i < roots.size(); ++i)
    adjacency[cursor[roots[i]]++] = values[i];
  const auto& lr = l[root]->vertices(); const auto& lv = l[1-root]->vertices();
  std::vector<std::vector<size_t>> selected(workers);
  #pragma omp parallel for num_threads(workers) schedule(static)
  for (size_t worker = 0; worker < workers; ++worker) {
    const size_t begin = lr.size() * worker / workers;
    const size_t end = lr.size() * (worker+1) / workers;
    auto& out = selected[worker]; out.reserve(end-begin);
    for (size_t i = begin; i < end; ++i) {
      bool exists = false;
      if (lr[i] < n) {
        for (size_t j = offsets[lr[i]]; j < offsets[lr[i]+1]; ++j) {
          if (adjacency[j] == lv[i]) { exists = true; break; }
        }
      }
      if (exists == (p.join_type == JoinKind::kSemiJoin)) out.push_back(i);
    }
  }
  size_t count = 0;
  for (const auto& part : selected) count += part.size();
  std::vector<size_t> selected_rows; selected_rows.reserve(count);
  for (const auto& part : selected)
    selected_rows.insert(selected_rows.end(),part.begin(),part.end());
  left.reshuffle(selected_rows);
  return std::move(left);
}
}  // namespace

class JoinOpr : public IOperator {
 public:
  JoinOpr(neug::execution::Pipeline&& left_pipeline,
          neug::execution::Pipeline&& right_pipeline,
          const JoinParams& join_params,
          std::optional<JoinIntersectDomainPlan> intersect = std::nullopt,
          std::optional<JoinScanDomainPlan> scan_domain = std::nullopt,
          std::unique_ptr<Pipeline> scan_pipeline = nullptr)
      : left_pipeline_(std::move(left_pipeline)),
        right_pipeline_(std::move(right_pipeline)),
        params_(join_params), intersect_(std::move(intersect)),
        scan_domain_(std::move(scan_domain)), scan_pipeline_(std::move(scan_pipeline)) {}

  std::string get_operator_name() const override { return "JoinOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    neug::execution::Context ret_dup(ctx);

    std::unique_ptr<neug::execution::OprTimer> left_timer =
        (timer != nullptr) ? std::make_unique<neug::execution::OprTimer>()
                           : nullptr;
    auto left_ctx =
        left_pipeline_.Execute(graph, std::move(ctx), params, left_timer.get());
    if (!left_ctx) {
      return left_ctx;
    }
    std::unique_ptr<neug::execution::OprTimer> right_timer =
        (timer != nullptr) ? std::make_unique<neug::execution::OprTimer>()
                           : nullptr;
    if (scan_domain_) {
      auto domain = collect_join_scan_domain(left_ctx.value(),
          scan_domain_->left_key, scan_domain_->label);
      if (domain) {
        MSVertexColumnBuilder builder(scan_domain_->label);
        const auto& reader = dynamic_cast<const StorageReadInterface&>(graph);
        for (auto vertex : *domain)
          if (reader.IsValidVertex(scan_domain_->label, vertex))
            builder.push_back_opt(vertex);
        ret_dup = Context();
        ret_dup.set(scan_domain_->scan_alias, builder.finish());
      } else {
        auto scanned = scan_pipeline_->Execute(graph, std::move(ret_dup), params,
                                               right_timer.get());
        if (!scanned) return scanned;
        ret_dup = std::move(scanned.value());
      }
      VLOG(2) << "JOIN_SCAN_DOMAIN enabled=" << bool(domain)
              << " domain=" << (domain ? domain->size() : 0);
    }
    auto right_ctx = right_pipeline_.Execute(graph, std::move(ret_dup), params,
                                             right_timer.get());
    if (!right_ctx) {
      return right_ctx;
    }
    if (intersect_) {
      // Nonoptional single-label values avoid NULL and mixed-label ambiguity.
      // The set only proves necessary membership; the original join still
      // checks every key and reproduces all left/right multiplicities.
      auto domain = collect_join_intersect_domain(
          left_ctx.value(), intersect_->left_key, intersect_->label);
      const auto* restriction = domain ? &*domain : nullptr;
      auto& read_graph = dynamic_cast<const StorageReadInterface&>(graph);
      const auto input_rows = right_ctx.value().row_num();
      right_ctx = Intersect::Binary_Intersect(
          read_graph, params, std::move(right_ctx.value()),
          EdgeAndNbrPredicate(nullptr, nullptr),
          EdgeAndNbrPredicate(nullptr, nullptr), intersect_->edges[0],
          intersect_->edges[1], intersect_->output_key, restriction);
      if (!right_ctx) return right_ctx;
      VLOG(2) << "JOIN_INTERSECT_DOMAIN enabled=" << (restriction != nullptr)
              << " domain=" << (domain ? domain->vertices.size() : 0)
              << " input_rows=" << input_rows
              << " output_rows=" << right_ctx.value().row_num();
    }
    if (NEUG_UNLIKELY(timer != nullptr)) {
      timer->add_child(std::move(left_timer));
      timer->add_child(std::move(right_timer));
    }
    if (auto fast = fill_vertex_pair_semi_join(left_ctx.value(), right_ctx.value(), params_, params))
      return std::move(*fast);
    return Join::join(std::move(left_ctx.value()), std::move(right_ctx.value()),
                      params_);
  }

 private:
  neug::execution::Pipeline left_pipeline_;
  neug::execution::Pipeline right_pipeline_;

  JoinParams params_;
  std::optional<JoinIntersectDomainPlan> intersect_;
  std::optional<JoinScanDomainPlan> scan_domain_;
  std::unique_ptr<Pipeline> scan_pipeline_;
};

neug::result<OpBuildResultT> JoinOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta ret_meta;
  std::vector<int> right_columns;
  auto& opr = plan.plan(op_idx).opr().join();
  JoinParams p;
  if (opr.left_keys().size() != opr.right_keys().size()) {
    LOG(ERROR) << "join keys size mismatch";
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& left_keys = opr.left_keys();

  for (int i = 0; i < left_keys.size(); i++) {
    if (!left_keys.Get(i).has_tag()) {
      LOG(ERROR) << "left_keys should have tag";
      return std::make_pair(nullptr, ContextMeta());
    }
    p.left_columns.push_back(left_keys.Get(i).tag().id());
  }
  const auto& right_keys = opr.right_keys();
  for (int i = 0; i < right_keys.size(); i++) {
    if (!right_keys.Get(i).has_tag()) {
      LOG(ERROR) << "right_keys should have tag";
      return std::make_pair(nullptr, ContextMeta());
    }
    p.right_columns.push_back(right_keys.Get(i).tag().id());
  }

  p.join_type = parse_join_kind(opr.join_kind());
  auto join_kind = plan.plan(op_idx).opr().join().join_kind();

  auto pair1_res = PlanParser::get().parse_execute_pipeline_with_meta(
      schema, ctx_meta, plan.plan(op_idx).opr().join().left_plan());

  if (!pair1_res) {
    return std::make_pair(nullptr, ContextMeta());
  }
  auto intersect = match_join_intersect_domain(opr);
  auto right_plan = opr.right_plan();
  if (intersect) right_plan.mutable_plan()->RemoveLast();
  auto scan_domain = match_join_scan_domain(opr);
  std::unique_ptr<Pipeline> scan_pipeline;
  ContextMeta right_input_meta = ctx_meta;
  if (scan_domain) {
    auto scan_plan = right_plan;
    scan_plan.mutable_plan()->DeleteSubrange(1, 2);
    auto prefix = PlanParser::get().parse_execute_pipeline_with_meta(
        schema, ctx_meta, scan_plan);
    if (!prefix) return std::make_pair(nullptr, ContextMeta());
    right_input_meta = prefix.value().second;
    scan_pipeline = std::make_unique<Pipeline>(std::move(prefix.value().first));
    right_plan.mutable_plan()->DeleteSubrange(0, 1);
  }
  auto pair2_res = PlanParser::get().parse_execute_pipeline_with_meta(
      schema, right_input_meta, right_plan);
  if (!pair2_res) {
    LOG(ERROR) << "failed to build right pipeline for join operator"
               << pair2_res.error().ToString();
    return std::make_pair(nullptr, ContextMeta());
  }
  auto pair1 = std::move(pair1_res.value());
  auto pair2 = std::move(pair2_res.value());
  if (intersect) pair2.second.set(intersect->output_key, DataType::VERTEX);
  const auto& ctx_meta1 = pair1.second;
  const auto& ctx_meta2 = pair2.second;
  if (join_kind == physical::Join_JoinKind::Join_JoinKind_SEMI ||
      join_kind == physical::Join_JoinKind::Join_JoinKind_ANTI) {
    ret_meta = ctx_meta1;
  } else if (join_kind == physical::Join_JoinKind::Join_JoinKind_INNER) {
    ret_meta = ctx_meta1;
    for (auto k : ctx_meta2.columns()) {
      ret_meta.set(k.first, k.second);
    }
  } else if (join_kind == physical::Join_JoinKind::Join_JoinKind_TIMES) {
    ret_meta = ctx_meta1;
    for (auto k : ctx_meta2.columns()) {
      ret_meta.set(k.first, k.second);
    }
  } else {
    if (join_kind != physical::Join_JoinKind::Join_JoinKind_LEFT_OUTER) {
      LOG(ERROR) << "unsupported join kind" << join_kind;
      return std::make_pair(nullptr, ContextMeta());
    }
    ret_meta = ctx_meta1;
    for (const auto& k : ctx_meta2.columns()) {
      if (std::find(p.right_columns.begin(), p.right_columns.end(), k.first) ==
          p.right_columns.end()) {
        ret_meta.set(k.first, k.second);
      }
    }
  }
  return std::make_pair(std::make_unique<JoinOpr>(std::move(pair1.first),
                                                  std::move(pair2.first), p,
                                                  std::move(intersect), std::move(scan_domain),
                                                  std::move(scan_pipeline)),
                        ret_meta);
}

class PrimaryKeyJoinOpr : public IOperator {
 public:
  PrimaryKeyJoinOpr(neug::execution::Pipeline&& right_pipeline,
                    const std::vector<label_t>& labels, int tag, int alias)
      : right_pipeline_(std::move(right_pipeline)),
        labels_(labels),
        tag_(tag),
        alias_(alias) {}

  std::string get_operator_name() const override { return "PrimaryJoinOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    neug::execution::Context ret_dup(ctx);
    std::unique_ptr<neug::execution::OprTimer> right_timer =
        (timer != nullptr) ? std::make_unique<neug::execution::OprTimer>()
                           : nullptr;
    auto right_ctx = right_pipeline_.Execute(graph, std::move(ret_dup), params,
                                             right_timer.get());
    if (!right_ctx) {
      return right_ctx;
    }
    if (NEUG_UNLIKELY(timer != nullptr)) {
      timer->add_child(std::move(right_timer));
    }
    return Join::pk_join(graph, std::move(right_ctx.value()), labels_, tag_,
                         alias_);
  }

 private:
  neug::execution::Pipeline right_pipeline_;
  std::vector<label_t> labels_;
  int tag_, alias_;
};

neug::result<OpBuildResultT> PrimaryKeyJoinOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta ret_meta;
  auto& opr = plan.plan(op_idx).opr().join();
  const auto& left_keys = opr.left_keys();
  const auto& right_keys = opr.right_keys();
  if (right_keys.size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  int tag = right_keys.Get(0).tag().id();
  if (left_keys.size() != 1) {
    return std::make_pair(nullptr, ContextMeta());
  }
  const auto& left_key = left_keys.Get(0);
  const auto& right_key = right_keys.Get(0);
  JoinKind join_kind = parse_join_kind(opr.join_kind());
  if (join_kind != JoinKind::kInnerJoin) {
    return std::make_pair(nullptr, ContextMeta());
  }
  if ((!left_key.has_property()) || right_key.has_property() ||
      (!left_key.property().has_key())) {
    return std::make_pair(nullptr, ContextMeta());
  }

  auto name = left_key.property().key().name();
  auto left_plan = plan.plan(op_idx).opr().join().left_plan();
  if (left_plan.plan_size() != 1 || (!left_plan.plan(0).opr().has_scan())) {
    LOG(ERROR) << "SPJoin left plan should be a scan operator";
    return std::make_pair(nullptr, ContextMeta());
  }

  const auto& scan_opr = left_plan.plan(0).opr().scan();
  if (scan_opr.has_idx_predicate() ||
      (scan_opr.has_params() && scan_opr.params().has_predicate())) {
    LOG(ERROR) << "PKJoin left scan operator should not have predicate";
    return std::make_pair(nullptr, ContextMeta());
  }
  int alias = scan_opr.has_alias() ? scan_opr.alias().value() : -1;
  const auto& vec = parse_tables(scan_opr.params());
  if (vec.size() != 1) {
    LOG(ERROR) << "PKJoin left scan operator should scan only one table";
    return std::make_pair(nullptr, ContextMeta());
  }
  for (label_t label : vec) {
    auto pk_name = std::get<1>(schema.get_vertex_primary_key(label)[0]);
    if (pk_name != name) {
      LOG(ERROR) << "PKJoin left key property should be the primary key of the "
                    "scanned table";
      return std::make_pair(nullptr, ContextMeta());
    }
  }

  auto right_res = PlanParser::get().parse_execute_pipeline_with_meta(
      schema, ctx_meta, plan.plan(op_idx).opr().join().right_plan());
  if (!right_res) {
    LOG(ERROR) << "failed to build right pipeline for join operator"
               << right_res.error().ToString();
    return std::make_pair(nullptr, ContextMeta());
  }
  auto pair = std::move(right_res.value());
  const auto& ctx_meta2 = pair.second;
  ret_meta.set(alias, DataType::VERTEX);
  for (auto k : ctx_meta2.columns()) {
    ret_meta.set(k.first, k.second);
  }
  return std::make_pair(std::make_unique<PrimaryKeyJoinOpr>(
                            std::move(pair.first), vec, tag, alias),
                        ret_meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
