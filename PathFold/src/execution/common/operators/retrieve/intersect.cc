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

#include "neug/execution/common/operators/retrieve/intersect.h"

#include <algorithm>
#include <atomic>
#include <exception>
#include <iterator>
#include <limits>
#include <mutex>
#include <thread>

#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/edge_identity.h"
#include "neug/execution/utils/params.h"
#include "neug/storages/graph/graph_interface.h"
#include "parallel_hashmap/phmap.h"

namespace neug {

namespace execution {

void get_labels(
    const EdgeExpandParams& eep, const StorageReadInterface& graph,
    std::vector<std::vector<std::pair<LabelTriplet, std::vector<DataTypeId>>>>&
        labels) {
  std::vector<std::pair<LabelTriplet, std::vector<DataTypeId>>> labels_i;
  for (const auto& label_triplet : eep.labels) {
    auto props = graph.schema().get_edge_properties_id(
        label_triplet.src_label, label_triplet.dst_label,
        label_triplet.edge_label);
    if (props.empty()) {
      labels_i.emplace_back(label_triplet, std::vector{DataTypeId::kEmpty});
    } else {
      labels_i.emplace_back(label_triplet, props);
    }
  }
  labels.push_back(std::move(labels_i));
}

static neug::result<neug::execution::Context> Binary_Intersect_SL_Impl(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, EdgeAndNbrPredicate&& left_pred,
    EdgeAndNbrPredicate&& right_pred, const EdgeExpandParams& eep0,
    const EdgeExpandParams& eep1, int alias,
    const IntersectVertexDomain* domain) {
  const auto& vertex_col0 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep0.v_tag).get());
  const auto& vertex_col1 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep1.v_tag).get());
  CHECK(eep0.labels.size() == 1 && eep1.labels.size() == 1)
      << "IntersectOprBeta only supports single label edge expand";
  CHECK(!eep0.is_optional && !eep1.is_optional)
      << "IntersectOprBeta does not support optional edge expand";
  size_t row_num = ctx.row_num();

  auto label = (eep0.dir == Direction::kOut ? eep0.labels[0].dst_label
                                            : eep0.labels[0].src_label);
  // A domain is only an output restriction. Preserve the original left-set /
  // right-bag behavior and all row offsets for the surviving candidates.
  if (domain != nullptr && domain->label != label) domain = nullptr;
  MSVertexColumnBuilder builder(label);
  std::vector<size_t> offsets;
  if (domain != nullptr && domain->vertices.empty()) {
    ctx.reshuffle(offsets);
    ctx.set(alias, builder.finish());
    return std::move(ctx);
  }
  // Reuse the allocation while keeping each input row's membership independent.
  // [merge] selection: each parallel edge is a separate binding, so a neighbor
  // with m left edges and n right edges emits m*n rows (develop kept a set).
  phmap::flat_hash_map<vid_t, size_t> vertex_set;

  for (size_t i = 0; i < row_num; ++i) {
    vertex_set.clear();

    auto v0 = vertex_col0->get_vertex(i);
    if (eep0.dir == Direction::kOut || eep0.dir == Direction::kBoth) {
      auto oview = graph.GetGenericOutgoingGraphView(
          v0.label_, eep0.labels[0].dst_label, eep0.labels[0].edge_label);
      auto oes = oview.get_edges(v0.vid_);
      for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
        vid_t vid = iter.get_vertex();
        if (domain != nullptr && !domain->vertices.contains(vid)) continue;
        if (left_pred(v0.label_, v0.vid_, label, vid, eep0.labels[0].edge_label,
                      Direction::kOut, iter.get_data_ptr())) {
          ++vertex_set[vid];
        }
      }
    }
    if (eep0.dir == Direction::kIn || eep0.dir == Direction::kBoth) {
      auto iview = graph.GetGenericIncomingGraphView(
          v0.label_, eep0.labels[0].src_label, eep0.labels[0].edge_label);
      auto ies = iview.get_edges(v0.vid_);
      for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
        vid_t vid = iter.get_vertex();
        if (domain != nullptr && !domain->vertices.contains(vid)) continue;
        if (left_pred(v0.label_, v0.vid_, label, vid, eep0.labels[0].edge_label,
                      Direction::kIn, iter.get_data_ptr())) {
          ++vertex_set[vid];
        }
      }
    }

    auto v1 = vertex_col1->get_vertex(i);

    if (eep1.dir == Direction::kOut || eep1.dir == Direction::kBoth) {
      auto oview = graph.GetGenericOutgoingGraphView(
          v1.label_, eep1.labels[0].dst_label, eep1.labels[0].edge_label);
      auto oes = oview.get_edges(v1.vid_);
      for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
        vid_t vid = iter.get_vertex();
        if (domain != nullptr && !domain->vertices.contains(vid)) continue;
        if (right_pred(v1.label_, v1.vid_, label, vid,
                       eep1.labels[0].edge_label, Direction::kOut,
                       iter.get_data_ptr())) {
          if (const auto found = vertex_set.find(vid); found != vertex_set.end()) {
            for (size_t occurrence = 0; occurrence < found->second; ++occurrence) {
              builder.push_back_opt(vid);
              offsets.emplace_back(i);
            }
          }
        }
      }
    }
    if (eep1.dir == Direction::kIn || eep1.dir == Direction::kBoth) {
      auto iview = graph.GetGenericIncomingGraphView(
          v1.label_, eep1.labels[0].src_label, eep1.labels[0].edge_label);
      auto ies = iview.get_edges(v1.vid_);
      for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
        vid_t vid = iter.get_vertex();
        if (domain != nullptr && !domain->vertices.contains(vid)) continue;
        if (right_pred(v1.label_, v1.vid_, label, vid,
                       eep1.labels[0].edge_label, Direction::kIn,
                       iter.get_data_ptr())) {
          if (const auto found = vertex_set.find(vid); found != vertex_set.end()) {
            for (size_t occurrence = 0; occurrence < found->second; ++occurrence) {
              builder.push_back_opt(vid);
              offsets.emplace_back(i);
            }
          }
        }
      }
    }
  }
  ctx.reshuffle(offsets);
  auto col = builder.finish();
  ctx.set(alias, std::move(col));
  return std::move(ctx);
}

static neug::result<neug::execution::Context> Binary_Intersect_ML_Impl(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, EdgeAndNbrPredicate&& left_pred,
    EdgeAndNbrPredicate&& right_pred, const EdgeExpandParams& eep0,
    const EdgeExpandParams& eep1, int alias) {
  const auto& vertex_col0 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep0.v_tag).get());
  const auto& vertex_col1 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep1.v_tag).get());

  CHECK(!eep0.is_optional && !eep1.is_optional)
      << "IntersectOprBeta does not support optional edge expand";
  size_t row_num = ctx.row_num();

  // TODO(luoxiaojian): use MLVertexColumnBuilderOpt
  MLVertexColumnBuilder builder;
  std::vector<size_t> offsets;

  for (size_t i = 0; i < row_num; ++i) {
    phmap::flat_hash_map<VertexRecord, uint32_t> vertex_set;

    auto v0 = vertex_col0->get_vertex(i);
    if (eep0.dir == Direction::kOut || eep0.dir == Direction::kBoth) {
      for (const auto& label_triplet : eep0.labels) {
        if (label_triplet.src_label != v0.label_) {
          continue;
        }
        auto oview = graph.GetGenericOutgoingGraphView(
            v0.label_, label_triplet.dst_label, label_triplet.edge_label);
        auto oes = oview.get_edges(v0.vid_);
        for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          if (left_pred(v0.label_, v0.vid_, label_triplet.dst_label, vid,
                        label_triplet.edge_label, Direction::kOut,
                        iter.get_data_ptr())) {
            auto rcd = VertexRecord{label_triplet.dst_label, vid};
            if (vertex_set.find(rcd) == vertex_set.end()) {
              vertex_set[rcd] = 0;
            }
            vertex_set[rcd]++;
          }
        }
      }
    }
    if (eep0.dir == Direction::kIn || eep0.dir == Direction::kBoth) {
      for (const auto& label_triplet : eep0.labels) {
        if (label_triplet.dst_label != v0.label_) {
          continue;
        }
        auto iview = graph.GetGenericIncomingGraphView(
            v0.label_, label_triplet.src_label, label_triplet.edge_label);
        auto ies = iview.get_edges(v0.vid_);
        for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          if (left_pred(v0.label_, v0.vid_, label_triplet.src_label, vid,
                        label_triplet.edge_label, Direction::kIn,
                        iter.get_data_ptr())) {
            auto rcd = VertexRecord{label_triplet.src_label, vid};
            if (vertex_set.find(rcd) == vertex_set.end()) {
              vertex_set[rcd] = 0;
            }
            vertex_set[rcd]++;
          }
        }
      }
    }
    auto v1 = vertex_col1->get_vertex(i);

    if (eep1.dir == Direction::kOut || eep1.dir == Direction::kBoth) {
      for (const auto& label_triplet : eep1.labels) {
        if (label_triplet.src_label != v1.label_) {
          continue;
        }
        auto oview = graph.GetGenericOutgoingGraphView(
            v1.label_, label_triplet.dst_label, label_triplet.edge_label);
        auto oes = oview.get_edges(v1.vid_);
        for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          if (right_pred(v1.label_, v1.vid_, label_triplet.dst_label, vid,
                         label_triplet.edge_label, Direction::kOut,
                         iter.get_data_ptr())) {
            auto rcd = VertexRecord{label_triplet.dst_label, vid};
            if (vertex_set.find(rcd) != vertex_set.end()) {
              uint32_t vertex_count = vertex_set[rcd];
              for (uint32_t _ = 0; _ < vertex_count; ++_) {
                builder.push_back_opt(rcd);
                offsets.emplace_back(i);
              }
            }
          }
        }
      }
    }
    if (eep1.dir == Direction::kIn || eep1.dir == Direction::kBoth) {
      for (const auto& label_triplet : eep1.labels) {
        if (label_triplet.dst_label != v1.label_) {
          continue;
        }
        auto iview = graph.GetGenericIncomingGraphView(
            v1.label_, label_triplet.src_label, label_triplet.edge_label);
        auto ies = iview.get_edges(v1.vid_);
        for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          VertexRecord v_record{label_triplet.src_label, vid};
          if (right_pred(v1.label_, v1.vid_, label_triplet.src_label, vid,
                         label_triplet.edge_label, Direction::kIn,
                         iter.get_data_ptr()) &&
              vertex_set.find(v_record) != vertex_set.end()) {
            uint32_t count = vertex_set[v_record];
            for (uint32_t _ = 0; _ < count; ++_) {
              builder.push_back_opt(v_record);
              offsets.emplace_back(i);
            }
          }
        }
      }
    }
  }
  ctx.reshuffle(offsets);
  auto col = builder.finish();
  ctx.set(alias, std::move(col));
  return std::move(ctx);
}

neug::result<neug::execution::Context> Intersect::Binary_Intersect(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, EdgeAndNbrPredicate&& left_pred,
    EdgeAndNbrPredicate&& right_pred, const EdgeExpandParams& eep0,
    const EdgeExpandParams& eep1, int alias,
    const IntersectVertexDomain* domain) {
  if (eep0.labels.size() == 1 && eep1.labels.size() == 1) {
    return Binary_Intersect_SL_Impl(graph, params, std::move(ctx),
                                    std::move(left_pred), std::move(right_pred),
                                    eep0, eep1, alias, domain);
  } else {
    return Binary_Intersect_ML_Impl(graph, params, std::move(ctx),
                                    std::move(left_pred), std::move(right_pred),
                                    eep0, eep1, alias);
  }
}

neug::result<neug::execution::Context> Intersect::Multiple_Intersect(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, std::vector<EdgeAndNbrPredicate>&& preds,
    const std::vector<EdgeExpandParams>& eeps, int vertex_alias) {
  std::vector<IVertexColumn*> vertex_cols;
  for (const auto& eep : eeps) {
    auto col = ctx.get(eep.v_tag);
    vertex_cols.push_back(dynamic_cast<IVertexColumn*>(col.get()));
  }
  size_t row_num = ctx.row_num();
  MLVertexColumnBuilder builder;
  std::vector<std::vector<std::pair<LabelTriplet, std::vector<DataTypeId>>>>
      labels;
  labels.reserve(eeps.size());

  for (size_t i = 0; i < eeps.size(); ++i) {
    get_labels(eeps[i], graph, labels);
    std::vector<LabelTriplet> label_triplets;
    for (const auto& p : labels.back()) {
      label_triplets.push_back(p.first);
    }
  }

  std::vector<size_t> offsets;

  for (size_t i = 0; i < row_num; ++i) {
    phmap::flat_hash_map<VertexRecord, size_t> vertex_set;
    auto v = vertex_cols[0]->get_vertex(i);
    if (eeps[0].dir == Direction::kOut || eeps[0].dir == Direction::kBoth) {
      for (const auto& label_triplet : eeps[0].labels) {
        if (label_triplet.src_label != v.label_) {
          continue;
        }
        auto oview = graph.GetGenericOutgoingGraphView(
            v.label_, label_triplet.dst_label, label_triplet.edge_label);
        auto oes = oview.get_edges(v.vid_);
        for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          if (preds[0](v.label_, v.vid_, label_triplet.dst_label, vid,
                       label_triplet.edge_label, Direction::kOut,
                       iter.get_data_ptr())) {
            VertexRecord v_record{label_triplet.dst_label, vid};
            if (vertex_set.find(v_record) == vertex_set.end()) {
              vertex_set.emplace(v_record, 0);
            }
            vertex_set[v_record]++;
          }
        }
      }
    }
    if (eeps[0].dir == Direction::kIn || eeps[0].dir == Direction::kBoth) {
      for (const auto& label_triplet : eeps[0].labels) {
        if (label_triplet.dst_label != v.label_) {
          continue;
        }
        auto iview = graph.GetGenericIncomingGraphView(
            v.label_, label_triplet.src_label, label_triplet.edge_label);
        auto ies = iview.get_edges(v.vid_);
        for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
          vid_t vid = iter.get_vertex();
          if (preds[0](v.label_, v.vid_, label_triplet.src_label, vid,
                       label_triplet.edge_label, Direction::kIn,
                       iter.get_data_ptr())) {
            VertexRecord v_record{label_triplet.src_label, vid};
            if (vertex_set.find(v_record) == vertex_set.end()) {
              vertex_set.emplace(v_record, 0);
            }
            vertex_set[v_record]++;
          }
        }
      }
    }

    for (size_t j = 1; j < eeps.size(); ++j) {
      phmap::flat_hash_map<VertexRecord, size_t> tmp_set;
      v = vertex_cols[j]->get_vertex(i);
      if (eeps[j].dir == Direction::kOut || eeps[j].dir == Direction::kBoth) {
        for (const auto& label_triplet : eeps[j].labels) {
          if (label_triplet.src_label != v.label_) {
            continue;
          }
          auto oview = graph.GetGenericOutgoingGraphView(
              v.label_, label_triplet.dst_label, label_triplet.edge_label);
          auto oes = oview.get_edges(v.vid_);
          for (auto iter = oes.begin(); iter != oes.end(); ++iter) {
            vid_t vid = iter.get_vertex();
            if (preds[j](v.label_, v.vid_, label_triplet.dst_label, vid,
                         label_triplet.edge_label, Direction::kOut,
                         iter.get_data_ptr())) {
              VertexRecord v_record{label_triplet.dst_label, vid};
              if (vertex_set.find(v_record) != vertex_set.end()) {
                if (tmp_set.find(v_record) == tmp_set.end()) {
                  tmp_set.emplace(v_record, 0);
                }
                tmp_set[v_record] += vertex_set[v_record];
              }
            }
          }
        }
      }
      if (eeps[j].dir == Direction::kIn || eeps[j].dir == Direction::kBoth) {
        for (const auto& label_triplet : eeps[j].labels) {
          if (label_triplet.dst_label != v.label_) {
            continue;
          }
          auto iview = graph.GetGenericIncomingGraphView(
              v.label_, label_triplet.src_label, label_triplet.edge_label);
          auto ies = iview.get_edges(v.vid_);
          for (auto iter = ies.begin(); iter != ies.end(); ++iter) {
            vid_t vid = iter.get_vertex();
            if (preds[j](v.label_, v.vid_, label_triplet.src_label, vid,
                         label_triplet.edge_label, Direction::kIn,
                         iter.get_data_ptr())) {
              VertexRecord v_record{label_triplet.src_label, vid};
              if (vertex_set.find(v_record) != vertex_set.end()) {
                if (tmp_set.find(v_record) == tmp_set.end()) {
                  tmp_set.emplace(v_record, 0);
                }
                tmp_set[v_record] += vertex_set[v_record];
              }
            }
          }
        }
      }
      std::swap(vertex_set, tmp_set);
      if (vertex_set.empty()) {
        break;  // No intersection found, skip to next row
      }
    }
    if (!vertex_set.empty()) {
      for (const auto& [v_record, cnt] : vertex_set) {
        for (size_t k = 0; k < cnt; ++k) {
          builder.push_back_opt(v_record);
          offsets.emplace_back(i);
        }
      }
    }
  }
  ctx.reshuffle(offsets);
  auto col = builder.finish();
  ctx.set(vertex_alias, std::move(col));
  return std::move(ctx);
}

namespace {

using IntersectEdgeValue =
    std::tuple<LabelTriplet, vid_t, vid_t, const void*, Direction>;

constexpr size_t kIntersectRowsPerWorkerBatch = 16384;
constexpr size_t kIntersectMinParallelRows = 32768;

struct PreparedEdgeExpand {
  LabelTriplet label;
  Direction direction;
  label_t anchor_label;
  label_t neighbor_label;
  GenericView view;
};

std::vector<PreparedEdgeExpand> prepare_edge_expands(
    const StorageReadInterface& graph, const EdgeExpandParams& eep) {
  std::vector<PreparedEdgeExpand> prepared;
  prepared.reserve(eep.labels.size() *
                   (eep.dir == Direction::kBoth ? 2 : 1));
  if (eep.dir == Direction::kOut || eep.dir == Direction::kBoth) {
    for (const auto& label : eep.labels) {
      prepared.push_back(
          {label, Direction::kOut, label.src_label, label.dst_label,
           graph.GetGenericOutgoingGraphView(
               label.src_label, label.dst_label, label.edge_label)});
    }
  }
  if (eep.dir == Direction::kIn || eep.dir == Direction::kBoth) {
    for (const auto& label : eep.labels) {
      prepared.push_back(
          {label, Direction::kIn, label.dst_label, label.src_label,
           graph.GetGenericIncomingGraphView(
               label.dst_label, label.src_label, label.edge_label)});
    }
  }
  return prepared;
}

struct MatchIndices {
  size_t first = std::numeric_limits<size_t>::max();
  std::vector<size_t> overflow;

  void push_back(size_t value) {
    if (first == std::numeric_limits<size_t>::max()) {
      first = value;
    } else {
      overflow.push_back(value);
    }
  }

  template <typename FUNC>
  void for_each(FUNC&& func) const {
    func(first);
    for (auto value : overflow) {
      func(value);
    }
  }
};

struct IntersectWithEdgeWorkerState {
  IntersectWithEdgeWorkerState(const std::vector<LabelTriplet>& left_labels,
                               const std::vector<LabelTriplet>& right_labels)
      : left_edge_builder(left_labels), right_edge_builder(right_labels) {}

  std::vector<IntersectEdgeValue> left_edges;
  phmap::flat_hash_map<VertexRecord, MatchIndices> left_matches;
  MLVertexColumnBuilder vertex_builder;
  BDMLEdgeColumnBuilder left_edge_builder;
  BDMLEdgeColumnBuilder right_edge_builder;
  std::vector<size_t> offsets;
};

template <bool APPLY_PREDICATES>
void intersect_with_edge_range(
    const IVertexColumn& left_vertices, const IVertexColumn& right_vertices,
    const std::vector<PreparedEdgeExpand>& left_expands,
    const std::vector<PreparedEdgeExpand>& right_expands,
    const EdgeAndNbrPredicate& left_pred,
    const EdgeAndNbrPredicate& right_pred,
    const std::vector<int>& edge_alias, size_t begin, size_t end,
    std::atomic<bool>* stop, IntersectWithEdgeWorkerState& state) {
  for (size_t row = begin;
       row < end && (stop == nullptr || !stop->load(std::memory_order_relaxed));
       ++row) {
    state.left_edges.clear();
    state.left_matches.clear();

    auto left_vertex = left_vertices.get_vertex(row);
    for (const auto& expand : left_expands) {
      if (expand.anchor_label != left_vertex.label_) {
        continue;
      }
      auto edges = expand.view.get_edges(left_vertex.vid_);
      for (auto iter = edges.begin(); iter != edges.end(); ++iter) {
        const vid_t neighbor = iter.get_vertex();
        if constexpr (APPLY_PREDICATES) {
          if (!left_pred(left_vertex.label_, left_vertex.vid_,
                         expand.neighbor_label, neighbor,
                         expand.label.edge_label, expand.direction,
                         iter.get_data_ptr())) {
            continue;
          }
        }

        const VertexRecord record{expand.neighbor_label, neighbor};
        const vid_t src = expand.direction == Direction::kOut
                              ? left_vertex.vid_
                              : neighbor;
        const vid_t dst = expand.direction == Direction::kOut
                              ? neighbor
                              : left_vertex.vid_;
        state.left_edges.emplace_back(expand.label, src, dst,
                                      iter.get_data_ptr(), expand.direction);
        state.left_matches[record].push_back(state.left_edges.size() - 1);
      }
    }

    auto right_vertex = right_vertices.get_vertex(row);
    for (const auto& expand : right_expands) {
      if (expand.anchor_label != right_vertex.label_) {
        continue;
      }
      auto edges = expand.view.get_edges(right_vertex.vid_);
      for (auto iter = edges.begin(); iter != edges.end(); ++iter) {
        const vid_t neighbor = iter.get_vertex();
        if constexpr (APPLY_PREDICATES) {
          if (!right_pred(right_vertex.label_, right_vertex.vid_,
                          expand.neighbor_label, neighbor,
                          expand.label.edge_label, expand.direction,
                          iter.get_data_ptr())) {
            continue;
          }
        }

        const VertexRecord record{expand.neighbor_label, neighbor};
        auto match = state.left_matches.find(record);
        if (match == state.left_matches.end()) {
          continue;
        }
        const vid_t src = expand.direction == Direction::kOut
                              ? right_vertex.vid_
                              : neighbor;
        const vid_t dst = expand.direction == Direction::kOut
                              ? neighbor
                              : right_vertex.vid_;
        match->second.for_each([&](size_t left_edge_index) {
          state.vertex_builder.push_back_opt(record);
          if (edge_alias[0] != -1) {
            std::apply(
                [&](const auto&... args) {
                  state.left_edge_builder.push_back_opt(args...);
                },
                state.left_edges[left_edge_index]);
          }
          if (edge_alias[1] != -1) {
            state.right_edge_builder.push_back_opt(
                expand.label, src, dst, iter.get_data_ptr(),
                expand.direction);
          }
          state.offsets.push_back(row);
        });
      }
    }
  }
}

void merge_intersect_worker(IntersectWithEdgeWorkerState& worker,
                            MLVertexColumnBuilder& vertex_builder,
                            BDMLEdgeColumnBuilder& left_edge_builder,
                            BDMLEdgeColumnBuilder& right_edge_builder,
                            std::vector<size_t>& offsets) {
  vertex_builder.append_from(worker.vertex_builder);
  left_edge_builder.append_from(worker.left_edge_builder);
  right_edge_builder.append_from(worker.right_edge_builder);
  offsets.insert(offsets.end(), std::make_move_iterator(worker.offsets.begin()),
                 std::make_move_iterator(worker.offsets.end()));
  worker.offsets.clear();
}

}  // namespace

neug::result<neug::execution::Context> Intersect::Multiple_Intersect_With_Edge(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, std::vector<EdgeAndNbrPredicate>&& preds,
    const std::vector<EdgeExpandParams>& eeps, int vertex_alias,
    const std::vector<int>& edge_aliases) {
  const size_t branch_count = eeps.size();
  CHECK(branch_count >= 2);
  CHECK(preds.size() == branch_count && edge_aliases.size() == branch_count);

  std::vector<const IVertexColumn*> vertices;
  std::vector<std::vector<PreparedEdgeExpand>> expands;
  std::vector<std::unique_ptr<BDMLEdgeColumnBuilder>> edge_builders(branch_count);
  for (size_t branch = 0; branch < branch_count; ++branch) {
    const auto& eep = eeps[branch];
    CHECK(!eep.is_optional)
        << "Intersect operator does not support optional edge expand.";
    vertices.push_back(
        dynamic_cast<const IVertexColumn*>(ctx.get(eep.v_tag).get()));
    CHECK(vertices.back() != nullptr);
    expands.push_back(prepare_edge_expands(graph, eep));
    if (edge_aliases[branch] != -1) {
      edge_builders[branch] =
          std::make_unique<BDMLEdgeColumnBuilder>(eep.labels);
    }
  }

  // A neighbor can have multiple matching edge entities in every branch.
  // Keeping one edge per neighbor, or dropping anonymous branches' repeats,
  // would change both COUNT and a retained edge's contribution to SUM.
  using NeighborEdges =
      phmap::flat_hash_map<VertexRecord, std::vector<EdgeRecord>>;
  std::vector<NeighborEdges> neighbors(branch_count);
  std::vector<const std::vector<EdgeRecord>*> matches(branch_count);
  std::vector<size_t> positions(branch_count);
  CanonicalEdgeIdentityResolver identities(graph);
  MLVertexColumnBuilder vertex_builder;
  std::vector<size_t> offsets;

  for (size_t row = 0; row < ctx.row_num(); ++row) {
    bool empty_branch = false;
    for (size_t branch = 0; branch < branch_count; ++branch) {
      auto& grouped = neighbors[branch];
      grouped.clear();
      if (vertices[branch]->is_optional() &&
          !vertices[branch]->has_value(row)) {
        empty_branch = true;
        break;
      }
      const auto anchor = vertices[branch]->get_vertex(row);
      for (const auto& expand : expands[branch]) {
        if (anchor.label_ != expand.anchor_label) {
          continue;
        }
        const auto adjacent = expand.view.get_edges(anchor.vid_);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
          const auto neighbor = it.get_vertex();
          if (!preds[branch](anchor.label_, anchor.vid_,
                             expand.neighbor_label, neighbor,
                             expand.label.edge_label, expand.direction,
                             it.get_data_ptr())) {
            continue;
          }
          EdgeRecord edge;
          edge.label = expand.label;
          edge.src = expand.direction == Direction::kOut ? anchor.vid_ : neighbor;
          edge.dst = expand.direction == Direction::kOut ? neighbor : anchor.vid_;
          edge.prop = it.get_data_ptr();
          edge.dir = expand.direction;
          edge.oe_offset = -1;
          edge.ie_offset = -1;
          if (edge_builders[branch]) {
            // The same entity reached via IN and OUT must have one identity,
            // including self-loops and equal-property parallel edges.
            edge.oe_offset = identities.outgoing_offset(
                edge.label, edge.src, edge.dst, edge.dir, it);
            if (edge.dir == Direction::kIn) {
              edge.ie_offset = it.get_offset();
            }
          }
          grouped[VertexRecord(expand.neighbor_label, neighbor)].push_back(edge);
        }
      }
      if (grouped.empty()) {
        empty_branch = true;
        break;
      }
    }
    if (empty_branch) {
      continue;
    }

    for (const auto& first : neighbors[0]) {
      matches[0] = &first.second;
      bool common_neighbor = true;
      for (size_t branch = 1; branch < branch_count; ++branch) {
        const auto found = neighbors[branch].find(first.first);
        if (found == neighbors[branch].end()) {
          common_neighbor = false;
          break;
        }
        matches[branch] = &found->second;
      }
      if (!common_neighbor) {
        continue;
      }

      // Enumerate the bag product without first multiplying its cardinality
      // (which could overflow) or materializing intermediate combinations.
      std::fill(positions.begin(), positions.end(), 0);
      while (true) {
        vertex_builder.push_back_opt(first.first);
        for (size_t branch = 0; branch < branch_count; ++branch) {
          if (edge_builders[branch]) {
            const auto& edge = (*matches[branch])[positions[branch]];
            edge_builders[branch]->push_back_opt(
                edge.label, edge.src, edge.dst, edge.prop, edge.dir,
                edge.oe_offset, edge.ie_offset);
          }
        }
        offsets.push_back(row);
        size_t digit = branch_count;
        for (; digit > 0; --digit) {
          const size_t branch = digit - 1;
          if (++positions[branch] < matches[branch]->size()) {
            break;
          }
          positions[branch] = 0;
        }
        if (digit == 0) {
          break;
        }
      }
    }
  }

  ctx.reshuffle(offsets);
  ctx.set(vertex_alias, vertex_builder.finish());
  for (size_t branch = 0; branch < branch_count; ++branch) {
    if (edge_builders[branch]) {
      ctx.set(edge_aliases[branch], edge_builders[branch]->finish());
    }
  }
  return std::move(ctx);
}

neug::result<neug::execution::Context> Intersect::Binary_Intersect_With_Edge(
    const StorageReadInterface& graph, const ParamsMap& params,
    neug::execution::Context&& ctx, EdgeAndNbrPredicate&& left_pred,
    EdgeAndNbrPredicate&& right_pred, const EdgeExpandParams& eep0,
    const EdgeExpandParams& eep1, int vertex_alias,
    const std::vector<int>& edge_alias, size_t requested_worker_count) {
  const auto& vertex_col0 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep0.v_tag).get());
  const auto& vertex_col1 =
      dynamic_cast<const IVertexColumn*>(ctx.get(eep1.v_tag).get());

  CHECK(!eep0.is_optional && !eep1.is_optional)
      << "Intersect operator does not support optional edge expand.";
  CHECK(edge_alias.size() == 2)
      << "Binary intersect requires two edge alias slots.";
  const size_t row_num = ctx.row_num();
  const bool has_predicates = left_pred.v_expr_ || left_pred.e_expr_ ||
                              right_pred.v_expr_ || right_pred.e_expr_;
  if (has_predicates || row_num < kIntersectMinParallelRows) {
    requested_worker_count = 1;
  }
  const size_t row_worker_limit =
      row_num == 0
          ? 1
          : (row_num - 1) / kIntersectRowsPerWorkerBatch + 1;
  size_t worker_count =
      std::min(std::max<size_t>(1, requested_worker_count), row_worker_limit);

  const auto left_expands = prepare_edge_expands(graph, eep0);
  const auto right_expands = prepare_edge_expands(graph, eep1);

  MLVertexColumnBuilder builder;
  std::vector<size_t> offsets;
  BDMLEdgeColumnBuilder left_edge_builder(eep0.labels);
  BDMLEdgeColumnBuilder right_edge_builder(eep1.labels);
  std::vector<IntersectWithEdgeWorkerState> worker_states;
  worker_states.reserve(worker_count);
  for (size_t worker = 0; worker < worker_count; ++worker) {
    worker_states.emplace_back(eep0.labels, eep1.labels);
  }

  const size_t batch_capacity = worker_count * kIntersectRowsPerWorkerBatch;
  for (size_t batch_begin = 0; batch_begin < row_num;
       batch_begin += batch_capacity) {
    const size_t batch_end =
        std::min(row_num, batch_begin + batch_capacity);
    const size_t active_workers =
        std::min(worker_count, batch_end - batch_begin);

    if (active_workers == 1) {
      if (has_predicates) {
        intersect_with_edge_range<true>(
            *vertex_col0, *vertex_col1, left_expands, right_expands, left_pred,
            right_pred, edge_alias, batch_begin, batch_end, nullptr,
            worker_states[0]);
      } else {
        intersect_with_edge_range<false>(
            *vertex_col0, *vertex_col1, left_expands, right_expands, left_pred,
            right_pred, edge_alias, batch_begin, batch_end, nullptr,
            worker_states[0]);
      }
    } else {
      std::atomic<bool> stop{false};
      std::mutex error_mutex;
      std::exception_ptr first_error;
      std::vector<std::thread> workers;
      workers.reserve(active_workers);

      auto join_workers = [&]() {
        for (auto& worker : workers) {
          if (worker.joinable()) {
            worker.join();
          }
        }
      };
      try {
        for (size_t worker = 0; worker < active_workers; ++worker) {
          const size_t begin =
              batch_begin + (batch_end - batch_begin) * worker / active_workers;
          const size_t end = batch_begin +
                             (batch_end - batch_begin) * (worker + 1) /
                                 active_workers;
          workers.emplace_back([&, worker, begin, end]() {
            try {
              intersect_with_edge_range<false>(
                  *vertex_col0, *vertex_col1, left_expands, right_expands,
                  left_pred, right_pred, edge_alias, begin, end, &stop,
                  worker_states[worker]);
            } catch (...) {
              stop.store(true, std::memory_order_relaxed);
              std::lock_guard<std::mutex> guard(error_mutex);
              if (!first_error) {
                first_error = std::current_exception();
              }
            }
          });
        }
      } catch (...) {
        stop.store(true, std::memory_order_relaxed);
        join_workers();
        throw;
      }
      join_workers();
      if (first_error) {
        std::rethrow_exception(first_error);
      }
    }

    for (size_t worker = 0; worker < active_workers; ++worker) {
      merge_intersect_worker(worker_states[worker], builder, left_edge_builder,
                             right_edge_builder, offsets);
    }
  }

  ctx.reshuffle(offsets);
  auto col = builder.finish();
  ctx.set(vertex_alias, std::move(col));

  if (edge_alias[0] != -1) {
    auto left_e_col = left_edge_builder.finish();
    ctx.set(edge_alias[0], std::move(left_e_col));
  }
  if (edge_alias[1] != -1) {
    auto right_e_col = right_edge_builder.finish();
    ctx.set(edge_alias[1], std::move(right_e_col));
  }

  return std::move(ctx);
}
}  // namespace execution

}  // namespace neug
