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

#include <algorithm>
#include <atomic>
#include <exception>
#include <mutex>
#include <thread>

#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/expression/special_predicates.h"
#include "neug/execution/utils/params.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/result.h"

namespace neug {

namespace execution {

class Scan {
 public:
  template <typename PRED_T>
  static neug::result<Context> scan_vertex(Context&& ctx,
                                           const IStorageInterface& gi,
                                           const ScanParams& params,
                                           const PRED_T& predicate,
                                           size_t requested_worker_count = 1) {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(gi);
    MSVertexColumnBuilder builder(params.tables[0]);
    for (auto label : params.tables) {
      auto vertices = graph.GetVertexSet(label);
      builder.start_label(label);
      constexpr size_t kMinParallelScanRows = 32768;
      constexpr size_t kMinParallelScanRowsPerWorker = 16384;
      const size_t worker_count =
          vertices.size() < kMinParallelScanRows
              ? 1
              : std::min(
                    requested_worker_count,
                    std::max<size_t>(
                        1, vertices.size() / kMinParallelScanRowsPerWorker));
      if (worker_count <= 1) {
        for (auto vid : vertices) {
          if (predicate(label, vid)) {
            builder.push_back_opt(vid);
          }
        }
        continue;
      }

      std::vector<std::vector<vid_t>> matches(worker_count);
      std::atomic<bool> failed{false};
      std::mutex error_mutex;
      std::exception_ptr first_error;
      std::vector<std::thread> workers;
      workers.reserve(worker_count);
      for (size_t worker = 0; worker < worker_count; ++worker) {
        const vid_t begin = static_cast<vid_t>(
            vertices.size() * worker / worker_count);
        const vid_t end = static_cast<vid_t>(
            vertices.size() * (worker + 1) / worker_count);
        workers.emplace_back([&, worker, begin, end]() {
          try {
            auto& output = matches[worker];
            output.reserve(static_cast<size_t>(end - begin));
            for (vid_t vid = begin; vid < end; ++vid) {
              if (failed.load(std::memory_order_relaxed)) {
                return;
              }
              if (graph.IsValidVertex(label, vid) && predicate(label, vid)) {
                output.push_back(vid);
              }
            }
          } catch (...) {
            failed.store(true, std::memory_order_relaxed);
            std::lock_guard<std::mutex> lock(error_mutex);
            if (!first_error) {
              first_error = std::current_exception();
            }
          }
        });
      }
      for (auto& worker : workers) {
        worker.join();
      }
      if (first_error) {
        std::rethrow_exception(first_error);
      }
      for (const auto& output : matches) {
        for (auto vid : output) {
          builder.push_back_opt(vid);
        }
      }
    }
    ctx.set(params.alias, builder.finish());
    return ctx;
  }

  static neug::result<Context> scan_vertex_with_special_vertex_predicate(
      Context&& ctx, const IStorageInterface& graph, const ScanParams& params,
      const SpecialPredicateConfig& config, const ParamsMap& query_params,
      size_t requested_worker_count = 1);

  static neug::result<Context> scan_vertex_with_special_vertex_predicates(
      Context&& ctx, const IStorageInterface& graph, const ScanParams& params,
      const std::vector<SpecialPredicateConfig>& configs,
      const ParamsMap& query_params, size_t requested_worker_count = 1);

  template <typename PRED_T>
  static neug::result<Context> filter_oids(Context&& ctx,
                                           const IStorageInterface& graph,
                                           const ScanParams& params,
                                           const PRED_T& predicate,
                                           const std::vector<Property>& oids) {
    if (params.tables.size() == 1) {
      label_t label = params.tables[0];
      MSVertexColumnBuilder builder(label);
      for (auto oid : oids) {
        vid_t vid;
        if (graph.GetVertexIndex(label, oid, vid)) {
          if (predicate(label, vid)) {
            builder.push_back_opt(vid);
          }
        }
      }
      ctx.set(params.alias, builder.finish());
    } else if (params.tables.size() > 1) {
      // TODO(luoxiaojian): use MSVertexColumnBuilder
      std::vector<std::pair<label_t, vid_t>> vids;

      for (auto label : params.tables) {
        for (auto oid : oids) {
          vid_t vid;
          if (graph.GetVertexIndex(label, oid, vid)) {
            if (predicate(label, vid)) {
              vids.emplace_back(label, vid);
            }
          }
        }
      }
      if (vids.size() == 1) {
        MSVertexColumnBuilder builder(vids[0].first);
        builder.push_back_opt(vids[0].second);
        ctx.set(params.alias, builder.finish());
      } else {
        MLVertexColumnBuilder builder;
        for (auto& pair : vids) {
          builder.push_back_vertex({pair.first, pair.second});
        }
        ctx.set(params.alias, builder.finish());
      }
    }
    return ctx;
  }

  static neug::result<Context> find_vertex_with_oid(
      Context&& ctx, const IStorageInterface& graph, label_t label,
      const Property& pk, int32_t alias);
};

}  // namespace execution

}  // namespace neug
