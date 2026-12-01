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
#pragma once

#include "neug/compiler/binder/rewriter/rewrite_events.h"
#include <mutex>
#include <cstdlib>
#include <shared_mutex>

#include "neug/compiler/planner/graph_planner.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/execute/pipeline.h"
#include "neug/execution/execute/plan_parser.h"
#include "neug/generated/proto/response/response.pb.h"
#include "neug/utils/access_mode.h"

namespace neug {
namespace execution {

struct CacheValue {
  Pipeline pipeline;
  ParamsMetaMap params_type;
  neug::MetaDatas result_schema;
  physical::ExecutionFlag flags;
  // Index rewrites committed while compiling this plan.
  uint64_t index_rewrites = 0;
  // The compile contained a FILL rewrite failure (audit A4): its plan runs
  // without the failed rewrite and is never cached.
  bool rewrite_contained = false;
  // [merge] S10: published by PrimeReadRewrite for an offline-selected plan.
  bool primed = false;
  std::shared_ptr<const std::string> execution_plan;

  CacheValue(Pipeline pipeline, ParamsMetaMap params_type,
             const neug::MetaDatas& result_schema,  // note: const&
             physical::ExecutionFlag flags,
             std::shared_ptr<const std::string> execution_plan = nullptr)
      : pipeline(std::move(pipeline)),
        params_type(std::move(params_type)),
        result_schema(result_schema),
        flags(flags), execution_plan(std::move(execution_plan)) {}
};

/**
 * @brief A global query cache to store compiled physical plans for queries for
 * a NeugDB instance. It could be shared across multiple NeugDBSession, but it
 * is not exactly global, since there could be multiple NeugDB instances in a
 * single process.
 *
 * The methods are all thread-safe.
 */
class GlobalQueryCache {
 public:
  GlobalQueryCache(std::shared_ptr<IGraphPlanner> planner)
      : planner_(planner), version_(0) {
    cache_.clear();
  }

  uint64_t version() const { return version_.load(); }

  result<std::shared_ptr<CacheValue>> Get(const Schema& schema,
                                          const std::string& query) {
    {
      std::shared_lock<std::shared_mutex> read_lock(mutex_);
      auto iter = cache_.find(query);
      if (iter != cache_.end()) {
        return iter->second;
      }
    }
    std::unique_lock<std::mutex> compile_lock(compile_mutex_);
    {
      std::shared_lock<std::shared_mutex> read_lock(mutex_);
      auto iter = cache_.find(query);
      if (iter != cache_.end()) {
        return iter->second;
      }
    }
    GS_AUTO(compiled, Compile(schema, query));
    if (compiled->rewrite_contained) return compiled;
    std::unique_lock<std::shared_mutex> write_lock(mutex_);
    return cache_.try_emplace(query, std::move(compiled)).first->second;
  }

  // The selector supplies an independently validated equivalent literal read.
  // Compile that text and publish its pipeline under the original request key.
  result<std::shared_ptr<CacheValue>> PrimeReadRewrite(
      const Schema& schema, const std::string& original_query,
      const std::string& rewritten_query) {
    std::unique_lock<std::mutex> compile_lock(compile_mutex_);
    if (planner_->analyzeMode(original_query) != AccessMode::kRead ||
        planner_->analyzeMode(rewritten_query) != AccessMode::kRead) {
      RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                          "A selector cache entry requires read queries"));
    }
    GS_AUTO(compiled, Compile(schema, rewritten_query));
    if (compiled->rewrite_contained) {
      RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                          "A selector cache entry requires a complete rewrite"));
    }
    if (!compiled->params_type.empty()) {
      RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                          "A selector cache entry requires a literal query"));
    }
    compiled->primed = true;
    std::unique_lock<std::shared_mutex> write_lock(mutex_);
    cache_.insert_or_assign(original_query, compiled);
    version_.fetch_add(1);
    return compiled;
  }

  void clear(const YAML::Node& schema, const std::string& statistics = "") {
    std::unique_lock<std::mutex> compile_lock(compile_mutex_);
    std::unique_lock<std::shared_mutex> write_lock(mutex_);
    version_.fetch_add(1);
    cache_.clear();
    if (!schema.IsNull()) {
      planner_->update_meta(schema);
    }
    if (!statistics.empty()) {
      planner_->update_statistics(statistics);
    }
  }

  void Erase(const std::string& query) {
    std::unique_lock<std::mutex> compile_lock(compile_mutex_);
    std::unique_lock<std::shared_mutex> write_lock(mutex_);
    cache_.erase(query);
  }

 private:
  result<std::shared_ptr<CacheValue>> Compile(const Schema& schema,
                                               const std::string& query) {
    // [merge] develop a094cbf6: record the rewrites committed by this compile.
    const auto rewrites_before = ::neug::binder::committedIndexRewrites;
    const auto contained_before = ::neug::binder::containedIndexRewriteFailures;
    GS_AUTO(plan_result, planner_->compilePlan(query));
    const auto index_rewrites = ::neug::binder::committedIndexRewrites - rewrites_before;
    const bool rewrite_contained =
        ::neug::binder::containedIndexRewriteFailures != contained_before;
    ContextMeta ctx_meta;
    GS_AUTO(pipeline_result, PlanParser::get().parse_execute_pipeline(
                                schema, ctx_meta, plan_result.first));
    neug::MetaDatas result_schema;
    for (const auto& name : parse_result_schema_column_names(plan_result.second)) {
      result_schema.add_name(name);
    }
    // Keep physical plan evidence with the exact cache entry when requested.
    std::shared_ptr<const std::string> execution_plan;
    const auto* capture = std::getenv("NEUG_CAPTURE_EXECUTION_PLAN");
    if (capture && std::string(capture) == "1")
      execution_plan = std::make_shared<const std::string>(
          plan_result.first.DebugString());
    auto value = std::make_shared<CacheValue>(
        std::move(pipeline_result.first),
        execution::PlanParser::parse_params_type(plan_result.first),
        result_schema, plan_result.first.flag(), std::move(execution_plan));
    value->index_rewrites = index_rewrites;
    value->rewrite_contained = rewrite_contained;
    return value;
  }

  GlobalQueryCache() : version_(0) {}
  std::shared_ptr<IGraphPlanner> planner_;
  std::atomic<uint64_t> version_;
  std::unordered_map<std::string, std::shared_ptr<CacheValue>> cache_;
  std::mutex compile_mutex_;
  std::shared_mutex mutex_;
};

/**
 * Only used in TP mode, one local query cache for each NeugDBSession.
 */
class LocalQueryCache {
 public:
  LocalQueryCache(std::shared_ptr<GlobalQueryCache> global_cache)
      : global_cache_(global_cache), version_(global_cache_->version()) {}
  ~LocalQueryCache() = default;
  result<std::shared_ptr<CacheValue>> Get(const Schema& schema,
                                          const std::string& query) {
    if (version_ != global_cache_->version()) {
      cache_.clear();
      version_ = global_cache_->version();
    }
    auto iter = cache_.find(query);
    if (iter != cache_.end()) {
      return iter->second;
    }
    GS_AUTO(cache_value_res, global_cache_->Get(schema, query));
    if (cache_value_res->rewrite_contained) return cache_value_res;
    cache_.emplace(query, cache_value_res);
    return cache_.at(query);
  }

  void clearGlobalCache(const YAML::Node& schema,
                        const std::string& statistics = "") {
    global_cache_->clear(schema, statistics);
    version_ = global_cache_->version();
    cache_.clear();
  }

 private:
  std::shared_ptr<GlobalQueryCache> global_cache_;
  uint64_t version_;
  std::unordered_map<std::string, std::shared_ptr<CacheValue>> cache_;
};
}  // namespace execution
}  // namespace neug
