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

#include "neug/execution/execute/ops/retrieve/scan.h"

#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/operators/retrieve/scan.h"
#include "neug/execution/common/types/value.h"
#include "neug/execution/execute/ops/retrieve/scan_utils.h"
#include "neug/execution/expression/predicates.h"
#include "neug/execution/utils/params.h"
#include "neug/utils/property/types.h"

namespace neug {
namespace execution {
class OprTimer;

namespace ops {

namespace {

size_t fill_scan_worker_count(const ParamsMap& params) {
  auto enabled = params.find(kInternalEnableFillScanParallelParam);
  auto threads = params.find(kInternalNumThreadsParam);
  if (enabled == params.end() || threads == params.end() ||
      !enabled->second.GetValue<bool>()) {
    return 1;
  }
  return static_cast<size_t>(
      std::max(1, threads->second.GetValue<int32_t>()));
}

}  // namespace

class FilterOidsGPredOpr : public IOperator {
 public:
  FilterOidsGPredOpr(ScanParams params,
                     const algebra::IndexPredicate_Triplet& oids,
                     std::unique_ptr<neug::execution::ExprBase>&& pred)
      : params_(params), oids_(oids), pred_(std::move(pred)) {}

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    ctx = Context();
    DataTypeId type =
        std::get<0>(graph.schema().get_vertex_primary_key(params_.tables[0])[0])
            .id();

    std::vector<Property> oids =
        ScanUtils::parse_ids_with_type(type, oids_, params);

    if (pred_ == nullptr) {
      if (params_.tables.size() == 1 && oids.size() == 1) {
        return Scan::find_vertex_with_oid(
            std::move(ctx), graph, params_.tables[0], oids[0], params_.alias);
      }
      return Scan::filter_oids(std::move(ctx), graph, params_, DummyPred(),
                               oids);
    } else {
      auto pred = pred_->bind(&graph, params);
      GeneralPred predicate_wrapper(std::move(pred));
      return Scan::filter_oids(std::move(ctx), graph, params_,
                               predicate_wrapper, oids);
    }
  }

  std::string get_operator_name() const override {
    return "FilterOidsGPredOpr";
  }

 private:
  ScanParams params_;
  algebra::IndexPredicate_Triplet oids_;
  std::unique_ptr<neug::execution::ExprBase> pred_;
};

// Reads vertex IDs from an input context column (e.g. UNWIND output) and
// does primary-key lookups.  Preserves the input context so downstream
// operators (Select, etc.) can still access the UNWIND columns.
class LookupVerticesByColumnOpr : public IOperator {
 public:
  LookupVerticesByColumnOpr(ScanParams params, int32_t source_alias,
                            int32_t prop_idx)
      : params_(params), source_alias_(source_alias), prop_idx_(prop_idx) {}

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    auto col = ctx.get(source_alias_);
    if (!col || col->size() == 0) {
      ctx = Context();
      return ctx;
    }
    std::vector<Property> oids;
    oids.reserve(col->size());
    for (size_t i = 0; i < col->size(); ++i) {
      auto val = col->get_elem(i);
      if (val.type().id() == DataTypeId::kList) {
        const auto& children = ListValue::GetChildren(val);
        if (prop_idx_ < static_cast<int32_t>(children.size()))
          oids.push_back(value_to_property(children[prop_idx_]));
      } else {
        oids.push_back(value_to_property(val));
      }
    }
    // Keep input context so Select(b.id=edge[1]) can still read edge[1].
    auto vtxCtx = Scan::filter_oids(Context(), graph, params_, DummyPred(), oids);
    if (!vtxCtx) return vtxCtx;
    auto vCol = vtxCtx.value().get(params_.alias);
    if (vCol) ctx.set(params_.alias, vCol);
    return ctx;
  }

  std::string get_operator_name() const override {
    return "LookupVerticesByColumnOpr";
  }

 private:
  ScanParams params_;
  int32_t source_alias_;
  int32_t prop_idx_;
};

class ScanWithSPredOpr : public IOperator {
 public:
  ScanWithSPredOpr(const ScanParams& scan_params,
                   const SpecialPredicateConfig& config)
      : scan_params_(scan_params), config_(config) {}

  ScanWithSPredOpr(const ScanParams& scan_params,
                   std::vector<SpecialPredicateConfig> configs)
      : scan_params_(scan_params), configs_(std::move(configs)) {}

  std::string get_operator_name() const override { return "ScanWithSPredOpr"; }

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    ctx = Context();

    if (configs_.empty()) {
      return Scan::scan_vertex_with_special_vertex_predicate(
          std::move(ctx), graph, scan_params_, config_, params,
          fill_scan_worker_count(params));
    }
    return Scan::scan_vertex_with_special_vertex_predicates(
        std::move(ctx), graph, scan_params_, configs_, params,
        fill_scan_worker_count(params));
  }

 private:
  ScanParams scan_params_;
  SpecialPredicateConfig config_;
  std::vector<SpecialPredicateConfig> configs_;
};

class ScanWithGPredOpr : public IOperator {
 public:
  ScanWithGPredOpr(const ScanParams& scan_params,
                   std::unique_ptr<neug::execution::ExprBase> pred)
      : scan_params_(scan_params), pred_(std::move(pred)) {}
  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    ctx = Context();
    if (pred_ == nullptr) {
      return Scan::scan_vertex(std::move(ctx), graph, scan_params_,
                               DummyPred(), fill_scan_worker_count(params));

    } else {
      auto pred = pred_->bind(&graph, params);
      GeneralPred pred_wrapper(std::move(pred));
      auto ret =
          Scan::scan_vertex(std::move(ctx), graph, scan_params_, pred_wrapper,
                            fill_scan_worker_count(params));
      return ret;
    }
  }
  std::string get_operator_name() const override { return "ScanWithGPredOpr"; }

 private:
  ScanParams scan_params_;
  std::unique_ptr<neug::execution::ExprBase> pred_;
};

neug::result<OpBuildResultT> ScanOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta ret_meta;
  int alias = -1;
  if (plan.plan(op_idx).opr().scan().has_alias()) {
    alias = plan.plan(op_idx).opr().scan().alias().value();
  }
  ret_meta.set(alias, DataType::VERTEX);
  const auto& scan_opr = plan.plan(op_idx).opr().scan();
  if (scan_opr.scan_opt() != physical::Scan::VERTEX) {
    LOG(ERROR) << "Currently only support scan vertex";
    return std::make_pair(nullptr, ret_meta);
  }
  if (!scan_opr.has_params()) {
    LOG(ERROR) << "Scan operator should have params";
    return std::make_pair(nullptr, ret_meta);
  }

  ScanParams scan_params;
  scan_params.alias = scan_opr.has_alias() ? scan_opr.alias().value() : -1;

  for (const auto& table : scan_opr.params().tables()) {
    scan_params.tables.emplace_back(table.id());
  }

  if (scan_opr.has_idx_predicate()) {
    if (!ScanUtils::check_idx_predicate(scan_opr)) {
      LOG(ERROR) << "Index predicate is not supported"
                 << scan_opr.DebugString();
      return std::make_pair(nullptr, ret_meta);
    }

    // without predicate
    std::unique_ptr<ExprBase> pred = nullptr;
    if (scan_opr.params().has_predicate()) {
      pred = parse_expression(scan_opr.params().predicate(), ctx_meta,
                              VarType::kVertex);
    }

    const algebra::IndexPredicate_Triplet& idxs =
        scan_opr.idx_predicate().or_predicates(0).predicates(0);

    if (idxs.value_case() == algebra::IndexPredicate_Triplet::kParam) {
      const std::string& pname = idxs.param().name();
      if (pname.size() > 5 && pname.substr(0, 5) == "$ctx_") {
        size_t u1 = pname.find('_', 5);
        int32_t srcAlias = std::stoi(pname.substr(5, u1 - 5));
        int32_t propIdx = std::stoi(pname.substr(u1 + 1));
        return std::make_pair(
            std::make_unique<LookupVerticesByColumnOpr>(scan_params, srcAlias, propIdx),
            ret_meta);
      }
    }

    return std::make_pair(std::make_unique<FilterOidsGPredOpr>(
                              scan_params, idxs, std::move(pred)),
                          ret_meta);

  } else {
    if (scan_opr.params().has_predicate()) {
      SpecialPredicateConfig config;
      if (is_special_vertex_predicate(schema, scan_params.tables,
                                      scan_opr.params().predicate(), config)) {
        return std::make_pair(
            std::make_unique<ScanWithSPredOpr>(scan_params, config), ret_meta);
      }
      std::vector<SpecialPredicateConfig> configs;
      if (parse_special_vertex_predicates(schema, scan_params.tables,
                                          scan_opr.params().predicate(),
                                          configs)) {
        return std::make_pair(
            std::make_unique<ScanWithSPredOpr>(scan_params, std::move(configs)),
            ret_meta);
      }
    }
    std::unique_ptr<ExprBase> pred = nullptr;
    if (scan_opr.params().has_predicate()) {
      pred = parse_expression(scan_opr.params().predicate(), ctx_meta,
                              VarType::kVertex);
    }
    return std::make_pair(
        std::make_unique<ScanWithGPredOpr>(scan_params, std::move(pred)),
        ret_meta);
  }
}

class DummySourceOpr : public IOperator {
 public:
  DummySourceOpr() {}

  neug::result<neug::execution::Context> Eval(
      IStorageInterface& graph_interface, const ParamsMap& params,
      neug::execution::Context&& ctx,
      neug::execution::OprTimer* timer) override {
    ctx = Context();
    ValueColumnBuilder<int32_t> builder;
    builder.push_back_opt(0);
    ctx.set(-1, builder.finish());
    return ctx;
  }

  std::string get_operator_name() const override { return "DummySourceOpr"; }
};  // namespace ops

neug::result<OpBuildResultT> DummySourceOprBuilder::Build(
    const neug::Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  return std::make_pair(std::make_unique<DummySourceOpr>(), ctx_meta);
}
}  // namespace ops
}  // namespace execution
}  // namespace neug
