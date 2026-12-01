/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include <cstddef>
#include <vector>

#include "neug/execution/common/types/graph_types.h"
#include "neug/execution/utils/params.h"
#include "neug/storages/graph/graph_interface.h"

namespace neug::execution::ops::detail {

struct LabeledVertex {
  label_t label;
  vid_t vid;

  bool operator==(const LabeledVertex& other) const {
    return label == other.label && vid == other.vid;
  }
};

struct LabeledVertexHash {
  size_t operator()(const LabeledVertex& vertex) const {
    return (static_cast<size_t>(vertex.label) << 32U) ^
           static_cast<size_t>(vertex.vid);
  }
};

enum class UniqueParentStatus { kNone, kUnique, kMultiple };

struct UniqueParentResult {
  UniqueParentStatus status = UniqueParentStatus::kNone;
  LabeledVertex parent{};
};

inline UniqueParentResult FindUniqueParent(
    const StorageReadInterface& graph, const LabeledVertex& vertex,
    const std::vector<LabelTriplet>& recursive_labels, Direction direction) {
  UniqueParentResult result;
  auto accept_parent = [&](label_t label, vid_t vid) {
    if (result.status == UniqueParentStatus::kUnique) {
      result.status = UniqueParentStatus::kMultiple;
      return false;
    }
    result.status = UniqueParentStatus::kUnique;
    result.parent = LabeledVertex{label, vid};
    return true;
  };

  for (const auto& triplet : recursive_labels) {
    if ((direction == Direction::kOut || direction == Direction::kBoth) &&
        triplet.src_label == vertex.label) {
      auto view = graph.GetGenericOutgoingGraphView(
          triplet.src_label, triplet.dst_label, triplet.edge_label);
      auto edges = view.get_edges(vertex.vid);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (!accept_parent(triplet.dst_label, it.get_vertex())) {
          return result;
        }
      }
    }
    if ((direction == Direction::kIn || direction == Direction::kBoth) &&
        triplet.dst_label == vertex.label) {
      auto view = graph.GetGenericIncomingGraphView(
          triplet.dst_label, triplet.src_label, triplet.edge_label);
      auto edges = view.get_edges(vertex.vid);
      for (auto it = edges.begin(); it != edges.end(); ++it) {
        if (!accept_parent(triplet.src_label, it.get_vertex())) {
          return result;
        }
      }
    }
  }
  return result;
}

}  // namespace neug::execution::ops::detail
