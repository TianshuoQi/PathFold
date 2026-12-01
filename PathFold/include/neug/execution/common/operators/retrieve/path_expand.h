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

#include <atomic>
#include <optional>
#include <thread>

#include "neug/execution/common/context.h"
#include "neug/execution/common/operators/retrieve/path_expand_impl.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/expression/special_predicates.h"
#include "neug/execution/utils/params.h"
#include "neug/utils/result.h"

namespace neug {

namespace execution {

class PathExpand {
 public:
  // PathExpand(expandOpt == Vertex && alias == -1 && resultOpt == END_V) +
  // GetV(opt == END)
  static neug::result<Context> edge_expand_v(const StorageReadInterface& graph, Context&& ctx,
                                             const PathExpandParams& params);
  static neug::result<Context> edge_expand_p(const StorageReadInterface& graph, Context&& ctx,
                                             const PathExpandParams& params);

  static neug::result<Context> edge_expand_p_unique(const StorageReadInterface& graph,
      Context&& ctx, const PathExpandParams& params, const UniquePathPredicates& predicates = {});

  static neug::result<Context> all_shortest_paths_with_given_source_and_dest(
      const StorageReadInterface& graph, Context&& ctx, const ShortestPathParams& params,
      const std::pair<label_t, vid_t>& dst);
  // single dst
  static neug::result<Context> single_source_single_dest_shortest_path(
      const StorageReadInterface& graph, Context&& ctx, const ShortestPathParams& params,
      std::pair<label_t, vid_t>& dest);

  template <typename PRED_T>
  static neug::result<Context> single_source_shortest_path_with_order_by_length_limit(
      const StorageReadInterface& graph, Context&& ctx, const ShortestPathParams& params,
      const PRED_T& pred, int limit_upper) {
    std::vector<size_t> shuffle_offset;
    auto input_vertex_col = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.start_tag));
    if (params.labels.size() == 1 && params.labels[0].src_label == params.labels[0].dst_label &&
        params.dir == Direction::kBoth && input_vertex_col->get_labels_set().size() == 1) {
      auto tup = single_source_shortest_path_with_order_by_length_limit_impl<PRED_T>(
          graph, *input_vertex_col, params.labels[0].edge_label, params.dir, params.hop_lower,
          params.hop_upper, pred, limit_upper);
      ctx.set_with_reshuffle(params.v_alias, std::get<0>(tup), std::get<2>(tup));
      ctx.set(params.alias, std::get<1>(tup));
      return ctx;
    }

    LOG(ERROR) << "not support edge property type ";
    RETURN_UNSUPPORTED_ERROR("not support edge property type ");
  }

  template <typename PRED_T>
  static neug::result<Context> single_source_shortest_path(const StorageReadInterface& graph,
                                                           Context&& ctx,
                                                           const ShortestPathParams& params,
                                                           const PRED_T& pred) {
    std::vector<size_t> shuffle_offset;
    auto input_vertex_col = std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.start_tag));
    if (params.labels.size() == 1 && params.labels[0].src_label == params.labels[0].dst_label &&
        params.dir == Direction::kBoth && input_vertex_col->get_labels_set().size() == 1) {
      auto tup = single_source_shortest_path_impl<PRED_T>(graph, *input_vertex_col,
                                                          params.labels[0].edge_label, params.dir,
                                                          params.hop_lower, params.hop_upper, pred);
      ctx.set_with_reshuffle(params.v_alias, std::get<0>(tup), std::get<2>(tup));
      ctx.set(params.alias, std::get<1>(tup));
      return ctx;
    }
    auto tup = default_single_source_shortest_path_impl<PRED_T>(
        graph, *input_vertex_col, params.labels, params.dir, params.hop_lower, params.hop_upper,
        pred);
    ctx.set_with_reshuffle(params.v_alias, std::get<0>(tup), std::get<2>(tup));
    ctx.set(params.alias, std::get<1>(tup));
    return ctx;
  }

  static neug::result<Context> single_source_shortest_path_with_special_vertex_predicate(
      const StorageReadInterface& graph, Context&& ctx, const ShortestPathParams& params,
      const SpecialPredicateConfig& config, const ParamsMap& query_params);

  template <typename PRED_T, typename NODE_PRED_T>
  static neug::result<Context> edge_expand_p_with_pred(const StorageReadInterface& graph,
                                                       Context&& ctx,
                                                       const PathExpandParams& params,
                                                       const PRED_T& pred, const NODE_PRED_T& node_pred) {
    if (params.opt != PathOpt::kArbitrary) {
      LOG(ERROR) << "only support arbitrary path expand with predicate";
      RETURN_UNSUPPORTED_ERROR("only support arbitrary path expand with predicate");
    }
    std::vector<size_t> shuffle_offset;
    auto& input_vertex_list = *std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.start_tag));
    auto label_sets = input_vertex_list.get_labels_set();
    auto labels = params.labels;
    std::vector<std::vector<LabelTriplet>> out_labels_map(graph.schema().vertex_label_frontier()),
        in_labels_map(graph.schema().vertex_label_frontier());
    for (const auto& triplet : labels) {
      out_labels_map[triplet.src_label].emplace_back(triplet);
      in_labels_map[triplet.dst_label].emplace_back(triplet);
    }
    auto dir = params.dir;
    std::vector<std::pair<Path, size_t>> input;
    std::vector<std::pair<Path, size_t>> output;

    PathColumnBuilder builder;

    if (dir == Direction::kOut) {
      foreach_vertex(input_vertex_list, [&](size_t index, label_t label, vid_t v) {
        auto p = Path(label, v);
        input.emplace_back(std::move(p), index);
      });
      int depth = 0;
      while (depth < params.hop_upper) {
        output.clear();
        if (depth + 1 < params.hop_upper) {
          for (auto& [path, index] : input) {
            auto end = path.end_node();
            // The current endpoint becomes an intermediate node only when
            // taking another hop. Zero-hop and terminal bindings stay valid.
            if (depth > 0 && !node_pred(end.label_, end.vid_)) continue;
            for (const auto& label_triplet : out_labels_map[end.label_]) {
              auto oview = graph.GetGenericOutgoingGraphView(end.label_, label_triplet.dst_label,
                                                             label_triplet.edge_label);
              auto oes = oview.get_edges(end.vid_);
              for (auto it = oes.begin(); it != oes.end(); ++it) {
                if (pred(label_triplet, end.vid_, it.get_vertex(), it.get_data_ptr())) {
                  Path new_path = path.expand(label_triplet.edge_label, label_triplet.dst_label,
                                              it.get_vertex(), Direction::kOut, it.get_data_ptr());
                  output.emplace_back(std::move(new_path), index);
                }
              }
            }
          }
        }

        if (depth >= params.hop_lower) {
          for (auto& [path, index] : input) {
            builder.push_back_opt(Path(path));
            shuffle_offset.push_back(index);
          }
        }
        if (depth + 1 >= params.hop_upper) {
          break;
        }

        input.clear();
        std::swap(input, output);
        ++depth;
      }
      ctx.set_with_reshuffle(params.alias, builder.finish(), shuffle_offset);

      return ctx;
    } else if (dir == Direction::kIn) {
      foreach_vertex(input_vertex_list, [&](size_t index, label_t label, vid_t v) {
        auto p = Path(label, v);
        input.emplace_back(std::move(p), index);
      });
      int depth = 0;
      while (depth < params.hop_upper) {
        output.clear();

        if (depth + 1 < params.hop_upper) {
          for (const auto& [path, index] : input) {
            auto end = path.end_node();
            // The current endpoint becomes an intermediate node only when
            // taking another hop. Zero-hop and terminal bindings stay valid.
            if (depth > 0 && !node_pred(end.label_, end.vid_)) continue;
            for (const auto& label_triplet : in_labels_map[end.label_]) {
              auto iview = graph.GetGenericIncomingGraphView(end.label_, label_triplet.src_label,
                                                             label_triplet.edge_label);
              auto ies = iview.get_edges(end.vid_);
              for (auto it = ies.begin(); it != ies.end(); ++it) {
                if (pred(label_triplet, it.get_vertex(), end.vid_, it.get_data_ptr())) {
                  Path new_path = path.expand(label_triplet.edge_label, label_triplet.src_label,
                                              it.get_vertex(), Direction::kIn, it.get_data_ptr());
                  output.emplace_back(std::move(new_path), index);
                }
              }
            }
          }
        }

        if (depth >= params.hop_lower) {
          for (auto& [path, index] : input) {
            builder.push_back_opt(Path(path));
            shuffle_offset.push_back(index);
          }
        }
        if (depth + 1 >= params.hop_upper) {
          break;
        }

        input.clear();
        std::swap(input, output);
        ++depth;
      }
      ctx.set_with_reshuffle(params.alias, builder.finish(), shuffle_offset);

      return ctx;

    } else if (dir == Direction::kBoth) {
      foreach_vertex(input_vertex_list, [&](size_t index, label_t label, vid_t v) {
        auto p = Path(label, v);
        input.emplace_back(std::move(p), index);
      });
      int depth = 0;
      while (depth < params.hop_upper) {
        output.clear();
        if (depth + 1 < params.hop_upper) {
          for (auto& [path, index] : input) {
            auto end = path.end_node();
            // The current endpoint becomes an intermediate node only when
            // taking another hop. Zero-hop and terminal bindings stay valid.
            if (depth > 0 && !node_pred(end.label_, end.vid_)) continue;
            for (const auto& label_triplet : out_labels_map[end.label_]) {
              auto oview = graph.GetGenericOutgoingGraphView(end.label_, label_triplet.dst_label,
                                                             label_triplet.edge_label);
              auto oes = oview.get_edges(end.vid_);
              for (auto it = oes.begin(); it != oes.end(); ++it) {
                if (pred(label_triplet, end.vid_, it.get_vertex(), it.get_data_ptr())) {
                  Path new_path = path.expand(label_triplet.edge_label, label_triplet.dst_label,
                                              it.get_vertex(), Direction::kOut, it.get_data_ptr());
                  output.emplace_back(std::move(new_path), index);
                }
              }
            }

            for (const auto& label_triplet : in_labels_map[end.label_]) {
              auto iview = graph.GetGenericIncomingGraphView(end.label_, label_triplet.src_label,
                                                             label_triplet.edge_label);
              auto ies = iview.get_edges(end.vid_);
              for (auto it = ies.begin(); it != ies.end(); ++it) {
                if (pred(label_triplet, it.get_vertex(), end.vid_, it.get_data_ptr())) {
                  Path new_path = path.expand(label_triplet.edge_label, label_triplet.src_label,
                                              it.get_vertex(), Direction::kIn, it.get_data_ptr());
                  output.emplace_back(std::move(new_path), index);
                }
              }
            }
          }
        }

        if (depth >= params.hop_lower) {
          for (auto& [path, index] : input) {
            builder.push_back_opt(Path(path));
            shuffle_offset.push_back(index);
          }
        }
        if (depth + 1 >= params.hop_upper) {
          break;
        }

        input.clear();
        std::swap(input, output);
        ++depth;
      }
      ctx.set_with_reshuffle(params.alias, builder.finish(), shuffle_offset);
      return ctx;
    }
    LOG(ERROR) << "not support path expand options";
    RETURN_UNSUPPORTED_ERROR("not support path expand options");
  }

  template <typename FUNC_T, typename PRED_T>
  static std::vector<Path> weighted_shortest_paths_from_source(
      const StorageReadInterface& graph, const PathExpandParams& params,
      const FUNC_T& weight_func, const PRED_T& pred, label_t source_label,
      vid_t source_vid) {
    std::vector<Path> paths;
    std::unordered_map<VertexRecord, double> dist;
    std::unordered_set<VertexRecord> visited;
    VertexRecord start_vr(source_label, source_vid);
    dist[start_vr] = 0;
    auto cmp = [](const Path& a, const Path& b) {
      double wa = a.get_weight();
      double wb = b.get_weight();
      return wa > wb;
    };
    std::priority_queue<Path, std::vector<Path>, decltype(cmp)> pq(cmp);
    Path root = Path(source_label, source_vid);
    root.set_weight(0.0);
    pq.push(root);
    while (!pq.empty()) {
      Path path = pq.top();
      label_t label = path.end_node().label_;
      vid_t cur = path.end_node().vid_;
      VertexRecord cur_vr(label, cur);
      if (visited.count(cur_vr) > 0) {
        pq.pop();
        continue;
      }
      visited.insert(cur_vr);
      pq.pop();
      auto path_len = path.length();
      if (path_len >= params.hop_lower && path_len < params.hop_upper) {
        paths.push_back(path);
      }
      if (path_len + 1 >= params.hop_upper) {
        continue;
      }
      for (LabelTriplet label_triplet : params.labels) {
        if (label_triplet.src_label != label &&
            label_triplet.dst_label != label) {
          continue;
        }

        if (label_triplet.src_label == label &&
            (params.dir == Direction::kOut ||
             params.dir == Direction::kBoth)) {
          auto oe_view = graph.GetGenericOutgoingGraphView(
              label_triplet.src_label, label_triplet.dst_label,
              label_triplet.edge_label);
          auto oes = oe_view.get_edges(cur);
          for (auto it = oes.begin(); it != oes.end(); ++it) {
            vid_t nbr = it.get_vertex();
            if (!pred(label_triplet, cur, nbr, it.get_data_ptr())) {
              continue;
            }
            VertexRecord nbr_vr(label_triplet.dst_label, nbr);
            double weight =
                weight_func(label_triplet, cur, nbr, it.get_data_ptr());
            if (dist.count(nbr_vr) == 0 ||
                dist[nbr_vr] > path.get_weight() + weight) {
              auto new_path = path.expand(
                  label_triplet.edge_label, label_triplet.dst_label, nbr,
                  Direction::kOut, it.get_data_ptr());
              new_path.set_weight(path.get_weight() + weight);
              dist[nbr_vr] = new_path.get_weight();

              pq.push(new_path);
            }
          }
        }
        if (label_triplet.dst_label == label &&
            (params.dir == Direction::kIn ||
             params.dir == Direction::kBoth)) {
          auto ie_view = graph.GetGenericIncomingGraphView(
              label_triplet.dst_label, label_triplet.src_label,
              label_triplet.edge_label);
          auto ies = ie_view.get_edges(cur);
          for (auto it = ies.begin(); it != ies.end(); ++it) {
            vid_t nbr = it.get_vertex();
            // Walking against the stored direction relaxes the edge
            // nbr -> cur, so accessors receive that edge's own endpoints.
            if (!pred(label_triplet, nbr, cur, it.get_data_ptr())) {
              continue;
            }
            VertexRecord nbr_vr(label_triplet.src_label, nbr);
            double weight =
                weight_func(label_triplet, nbr, cur, it.get_data_ptr());
            if (dist.count(nbr_vr) == 0 ||
                dist[nbr_vr] > path.get_weight() + weight) {
              auto new_path = path.expand(
                  label_triplet.edge_label, label_triplet.src_label, nbr,
                  Direction::kOut, it.get_data_ptr());
              new_path.set_weight(path.get_weight() + weight);
              dist[nbr_vr] = new_path.get_weight();

              pq.push(new_path);
            }
          }
        }
      }
    }
    return paths;
  }

  template <typename FUNC_T, typename PRED_T>
  static std::vector<Path> weighted_shortest_paths_from_source_to_targets(
      const StorageReadInterface& graph, const PathExpandParams& params,
      const FUNC_T& weight_func, const PRED_T& pred, label_t source_label,
      vid_t source_vid, const std::unordered_set<VertexRecord>& targets,
      bool stop_at_nearest_target = false) {
    std::vector<Path> paths;
    if (targets.empty()) {
      return paths;
    }

    struct QueueEntry {
      VertexRecord vertex;
      double distance;
      int32_t hops;
    };
    struct Predecessor {
      VertexRecord vertex;
      label_t edge_label;
      Direction direction;
      const void* data;
    };
    auto cmp = [](const QueueEntry& lhs, const QueueEntry& rhs) {
      return lhs.distance > rhs.distance;
    };
    auto build_path =
        [&](const VertexRecord& target,
            const std::unordered_map<VertexRecord, Predecessor>& predecessors,
            double distance) {
          std::vector<std::pair<VertexRecord, Predecessor>> reverse_steps;
          auto current = target;
          while (!(current.label() == source_label &&
                   current.vid() == source_vid)) {
            auto predecessor = predecessors.find(current);
            if (predecessor == predecessors.end()) {
              return Path();
            }
            reverse_steps.emplace_back(current, predecessor->second);
            current = predecessor->second.vertex;
          }
          Path path(source_label, source_vid);
          for (auto it = reverse_steps.rbegin(); it != reverse_steps.rend();
               ++it) {
            path = path.expand(it->second.edge_label, it->first.label(),
                               it->first.vid(), it->second.direction,
                               it->second.data);
          }
          path.set_weight(distance);
          return path;
        };

    std::unordered_set<VertexRecord> remaining_targets = targets;
    std::unordered_map<VertexRecord, double> dist;
    std::unordered_map<VertexRecord, Predecessor> predecessors;
    VertexRecord start_vr(source_label, source_vid);
    dist.emplace(start_vr, 0.0);
    std::priority_queue<QueueEntry, std::vector<QueueEntry>, decltype(cmp)> pq(
        cmp);
    pq.push({start_vr, 0.0, 0});
    std::optional<double> nearest_target_distance;
    while (!pq.empty()) {
      const auto entry = pq.top();
      pq.pop();
      if (nearest_target_distance.has_value() &&
          entry.distance > *nearest_target_distance) {
        break;
      }
      auto current_distance = dist.find(entry.vertex);
      if (current_distance == dist.end() ||
          entry.distance != current_distance->second) {
        continue;
      }
      const auto label = entry.vertex.label();
      const auto cur = entry.vertex.vid();
      if (entry.hops >= params.hop_lower && entry.hops < params.hop_upper &&
          remaining_targets.erase(entry.vertex) > 0) {
        auto path =
            build_path(entry.vertex, predecessors, entry.distance);
        if (!path.is_null()) {
          paths.push_back(std::move(path));
        }
        if (stop_at_nearest_target) {
          nearest_target_distance = entry.distance;
        } else if (remaining_targets.empty()) {
          break;
        }
      }
      if (entry.hops + 1 >= params.hop_upper) {
        continue;
      }
      for (LabelTriplet label_triplet : params.labels) {
        if (label_triplet.src_label != label &&
            label_triplet.dst_label != label) {
          continue;
        }

        if (label_triplet.src_label == label &&
            (params.dir == Direction::kOut ||
             params.dir == Direction::kBoth)) {
          auto oe_view = graph.GetGenericOutgoingGraphView(
              label_triplet.src_label, label_triplet.dst_label,
              label_triplet.edge_label);
          auto oes = oe_view.get_edges(cur);
          for (auto it = oes.begin(); it != oes.end(); ++it) {
            vid_t nbr = it.get_vertex();
            if (!pred(label_triplet, cur, nbr, it.get_data_ptr())) {
              continue;
            }
            VertexRecord nbr_vr(label_triplet.dst_label, nbr);
            double weight =
                weight_func(label_triplet, cur, nbr, it.get_data_ptr());
            const auto candidate = entry.distance + weight;
            auto old_distance = dist.find(nbr_vr);
            if (old_distance == dist.end() ||
                old_distance->second > candidate) {
              dist[nbr_vr] = candidate;
              predecessors.insert_or_assign(
                  nbr_vr,
                  Predecessor{entry.vertex, label_triplet.edge_label,
                              Direction::kOut, it.get_data_ptr()});
              pq.push({nbr_vr, candidate, entry.hops + 1});
            }
          }
        }
        if (label_triplet.dst_label == label &&
            (params.dir == Direction::kIn ||
             params.dir == Direction::kBoth)) {
          auto ie_view = graph.GetGenericIncomingGraphView(
              label_triplet.dst_label, label_triplet.src_label,
              label_triplet.edge_label);
          auto ies = ie_view.get_edges(cur);
          for (auto it = ies.begin(); it != ies.end(); ++it) {
            vid_t nbr = it.get_vertex();
            if (!pred(label_triplet, nbr, cur, it.get_data_ptr())) {
              continue;
            }
            VertexRecord nbr_vr(label_triplet.src_label, nbr);
            double weight =
                weight_func(label_triplet, nbr, cur, it.get_data_ptr());
            const auto candidate = entry.distance + weight;
            auto old_distance = dist.find(nbr_vr);
            if (old_distance == dist.end() ||
                old_distance->second > candidate) {
              dist[nbr_vr] = candidate;
              predecessors.insert_or_assign(
                  nbr_vr,
                  Predecessor{entry.vertex, label_triplet.edge_label,
                              Direction::kOut, it.get_data_ptr()});
              pq.push({nbr_vr, candidate, entry.hops + 1});
            }
          }
        }
      }
    }
    return paths;
  }

  template <typename FUNC_T, typename PRED_T>
  static neug::result<Context> any_weighted_shortest_path(
      const StorageReadInterface& graph, Context&& ctx,
      const PathExpandParams& params, const FUNC_T& weight_func,
      const PRED_T& pred) {
    auto col = ctx.get(params.start_tag);
    auto& input_vertex_list = *std::dynamic_pointer_cast<IVertexColumn>(col);
    PathColumnBuilder path_builder;
    std::vector<size_t> shuffle_offset;
    foreach_vertex(input_vertex_list, [&](size_t index, label_t label, vid_t v) {
      auto paths = weighted_shortest_paths_from_source(
          graph, params, weight_func, pred, label, v);
      for (const auto& path : paths) {
        path_builder.push_back_opt(path);
        shuffle_offset.push_back(index);
      }
    });
    ctx.set_with_reshuffle(params.alias, path_builder.finish(), shuffle_offset);
    return ctx;
  }

  template <typename FUNC_T, typename PRED_T>
  static neug::result<Context> parallel_any_weighted_shortest_path(
      const StorageReadInterface& graph, Context&& ctx,
      const PathExpandParams& params, const FUNC_T& weight_func,
      const PRED_T& pred, uint32_t thread_count) {
    auto col = ctx.get(params.start_tag);
    auto& input_vertex_list = *std::dynamic_pointer_cast<IVertexColumn>(col);
    struct SourceVertex {
      size_t row_index;
      label_t label;
      vid_t vid;
    };
    std::vector<SourceVertex> sources;
    foreach_vertex(input_vertex_list, [&](size_t index, label_t label, vid_t v) {
      sources.push_back({index, label, v});
    });
    if (sources.empty()) {
      PathColumnBuilder path_builder;
      ctx.set_with_reshuffle(params.alias, path_builder.finish(), {});
      return ctx;
    }
    auto workers = std::min<size_t>(
        std::max<uint32_t>(1, thread_count), sources.size());
    if (workers == 1) {
      return any_weighted_shortest_path(graph, std::move(ctx), params,
                                        weight_func, pred);
    }

    std::vector<std::vector<Path>> paths_by_source(sources.size());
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
          paths_by_source[source_idx] = weighted_shortest_paths_from_source(
              graph, params, weight_func, pred, source.label, source.vid);
        }
      });
    }
    for (auto& thread : threads) {
      thread.join();
    }

    PathColumnBuilder path_builder;
    std::vector<size_t> shuffle_offset;
    for (size_t source_idx = 0; source_idx < sources.size(); ++source_idx) {
      for (const auto& path : paths_by_source[source_idx]) {
        path_builder.push_back_opt(path);
        shuffle_offset.push_back(sources[source_idx].row_index);
      }
    }
    ctx.set_with_reshuffle(params.alias, path_builder.finish(), shuffle_offset);
    return ctx;
  }
};

}  // namespace execution

}  // namespace neug
