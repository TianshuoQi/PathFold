/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 */
#pragma once

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <iterator>
#include <limits>
#include <memory>
#include <set>
#include <string>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/utils/exception/exception.h"

namespace neug::execution {

struct InternalEdgePartition {
  label_t source_label;
  label_t destination_label;
  size_t source_vertex_count;
  size_t destination_vertex_count;
  std::vector<vid_t> source_lids;
  std::vector<vid_t> destination_lids;
  std::vector<size_t> degree_chunk_groups;
  std::vector<size_t> edge_chunk_ends;
  std::vector<std::vector<uint32_t>> out_degree_chunks;
  std::vector<std::vector<uint32_t>> in_degree_chunks;
};

class InternalEdgePartitionedData {
 public:
  explicit InternalEdgePartitionedData(
      std::unordered_map<label_t, size_t> vertex_counts = {})
      : vertex_counts_(std::move(vertex_counts)) {}

  void add(VertexRecord source, VertexRecord destination) {
    const auto key = partition_key(source.label_, destination.label_);
    auto iter = partition_indices_.find(key);
    if (iter == partition_indices_.end()) {
      const size_t index = partitions_.size();
      partition_indices_.emplace(key, index);
      partitions_.push_back(
          {source.label_, destination.label_,
           vertex_counts_.at(source.label_),
           vertex_counts_.at(destination.label_)});
      source_labels_.insert(source.label_);
      destination_labels_.insert(destination.label_);
      iter = partition_indices_.find(key);
    }
    auto& partition = partitions_[iter->second];
    if (source.vid_ >= partition.source_vertex_count ||
        destination.vid_ >= partition.destination_vertex_count) {
      THROW_INVALID_ARGUMENT_EXCEPTION(
          "Internal edge endpoint is out of range");
    }
    partition.source_lids.push_back(source.vid_);
    partition.destination_lids.push_back(destination.vid_);
    ++size_;
  }

  void append_from(InternalEdgePartitionedData&& other,
                   size_t degree_chunk_group) {
    for (auto& other_partition : other.partitions_) {
      if (!other_partition.out_degree_chunks.empty() ||
          !other_partition.in_degree_chunks.empty() ||
          !other_partition.edge_chunk_ends.empty() ||
          !other_partition.degree_chunk_groups.empty() ||
          other_partition.source_lids.size() !=
              other_partition.destination_lids.size()) {
        THROW_INVALID_ARGUMENT_EXCEPTION(
            "Worker-local edge partition has invalid chunk state");
      }
      auto* partition = find_mutable(other_partition.source_label,
                                     other_partition.destination_label);
      if (partition == nullptr) {
        const auto key = partition_key(other_partition.source_label,
                                       other_partition.destination_label);
        partition_indices_.emplace(key, partitions_.size());
        source_labels_.insert(other_partition.source_label);
        destination_labels_.insert(other_partition.destination_label);
        other_partition.degree_chunk_groups.push_back(degree_chunk_group);
        other_partition.edge_chunk_ends.push_back(
            other_partition.source_lids.size());
        partitions_.push_back(std::move(other_partition));
        continue;
      }
      partition->source_lids.insert(
          partition->source_lids.end(),
          std::make_move_iterator(other_partition.source_lids.begin()),
          std::make_move_iterator(other_partition.source_lids.end()));
      partition->destination_lids.insert(
          partition->destination_lids.end(),
          std::make_move_iterator(other_partition.destination_lids.begin()),
          std::make_move_iterator(other_partition.destination_lids.end()));
      std::vector<vid_t>().swap(other_partition.source_lids);
      std::vector<vid_t>().swap(other_partition.destination_lids);
      if (partition->degree_chunk_groups.back() == degree_chunk_group) {
        partition->edge_chunk_ends.back() = partition->source_lids.size();
      } else {
        partition->degree_chunk_groups.push_back(degree_chunk_group);
        partition->edge_chunk_ends.push_back(partition->source_lids.size());
      }
    }
    size_ += other.size_;
    other.size_ = 0;
  }

  void build_degree_chunks(size_t requested_worker_count) {
    struct CountTask {
      InternalEdgePartition* partition;
      size_t chunk;
      size_t begin;
      size_t end;
    };

    std::vector<CountTask> tasks;
    for (auto& partition : partitions_) {
      if (partition.source_lids.size() != partition.destination_lids.size() ||
          partition.edge_chunk_ends.empty() ||
          partition.edge_chunk_ends.size() !=
              partition.degree_chunk_groups.size()) {
        THROW_INVALID_ARGUMENT_EXCEPTION(
            "Merged internal edge partition has invalid chunk boundaries");
      }
      partition.out_degree_chunks.assign(
          partition.edge_chunk_ends.size(),
          std::vector<uint32_t>(partition.source_vertex_count, 0));
      partition.in_degree_chunks.assign(
          partition.edge_chunk_ends.size(),
          std::vector<uint32_t>(partition.destination_vertex_count, 0));
      size_t begin = 0;
      for (size_t chunk = 0; chunk < partition.edge_chunk_ends.size();
           ++chunk) {
        const size_t end = partition.edge_chunk_ends[chunk];
        if (end <= begin || end > partition.source_lids.size()) {
          THROW_INVALID_ARGUMENT_EXCEPTION(
              "Merged internal edge partition has invalid chunk range");
        }
        tasks.push_back({&partition, chunk, begin, end});
        begin = end;
      }
      if (begin != partition.source_lids.size()) {
        THROW_INVALID_ARGUMENT_EXCEPTION(
            "Internal edge chunks do not cover all endpoints");
      }
    }

    std::atomic<size_t> next_task{0};
    std::atomic<bool> failed{false};
    const size_t worker_count = std::min(
        std::max<size_t>(1, requested_worker_count),
        std::max<size_t>(1, tasks.size()));
    auto count_worker = [&]() {
      while (!failed.load(std::memory_order_relaxed)) {
        const size_t task_index =
            next_task.fetch_add(1, std::memory_order_relaxed);
        if (task_index >= tasks.size()) {
          return;
        }
        auto& task = tasks[task_index];
        auto& out_degrees =
            task.partition->out_degree_chunks[task.chunk];
        auto& in_degrees = task.partition->in_degree_chunks[task.chunk];
        for (size_t edge = task.begin; edge < task.end; ++edge) {
          const vid_t source = task.partition->source_lids[edge];
          const vid_t destination = task.partition->destination_lids[edge];
          if (source >= out_degrees.size() ||
              destination >= in_degrees.size() ||
              out_degrees[source] ==
                  static_cast<uint32_t>(std::numeric_limits<int>::max()) ||
              in_degrees[destination] ==
                  static_cast<uint32_t>(std::numeric_limits<int>::max())) {
            failed.store(true, std::memory_order_relaxed);
            return;
          }
          ++out_degrees[source];
          ++in_degrees[destination];
        }
      }
    };
    if (worker_count == 1) {
      count_worker();
    } else {
      std::vector<std::thread> workers;
      workers.reserve(worker_count);
      for (size_t worker = 0; worker < worker_count; ++worker) {
        workers.emplace_back(count_worker);
      }
      for (auto& worker : workers) {
        worker.join();
      }
    }
    if (failed.load(std::memory_order_relaxed)) {
      THROW_INVALID_ARGUMENT_EXCEPTION(
          "Internal edge endpoint or degree is out of range");
    }
  }

  size_t size() const { return size_; }

  const InternalEdgePartition* find(label_t source_label,
                                    label_t destination_label) const {
    auto iter =
        partition_indices_.find(partition_key(source_label, destination_label));
    if (iter == partition_indices_.end()) {
      return nullptr;
    }
    return &partitions_[iter->second];
  }

  VertexRecord get_vertex(size_t index, bool source) const {
    for (const auto& partition : partitions_) {
      if (index < partition.source_lids.size()) {
        return source
            ? VertexRecord{partition.source_label,
                           partition.source_lids[index]}
            : VertexRecord{partition.destination_label,
                           partition.destination_lids[index]};
      }
      index -= partition.source_lids.size();
    }
    LOG(FATAL) << "Internal edge endpoint index out of range";
    return {std::numeric_limits<label_t>::max(),
            std::numeric_limits<vid_t>::max()};
  }

  const std::set<label_t>& labels(bool source) const {
    return source ? source_labels_ : destination_labels_;
  }

 private:
  InternalEdgePartition* find_mutable(label_t source_label,
                                      label_t destination_label) {
    auto iter =
        partition_indices_.find(partition_key(source_label, destination_label));
    return iter == partition_indices_.end() ? nullptr
                                             : &partitions_[iter->second];
  }

  static uint16_t partition_key(label_t source_label,
                                label_t destination_label) {
    return (static_cast<uint16_t>(source_label) << 8) |
           static_cast<uint16_t>(destination_label);
  }

  std::vector<InternalEdgePartition> partitions_;
  std::unordered_map<uint16_t, size_t> partition_indices_;
  std::set<label_t> source_labels_;
  std::set<label_t> destination_labels_;
  std::unordered_map<label_t, size_t> vertex_counts_;
  size_t size_ = 0;
};

class InternalEdgeEndpointColumn : public IVertexColumn {
 public:
  InternalEdgeEndpointColumn(
      std::shared_ptr<const InternalEdgePartitionedData> data, bool source)
      : data_(std::move(data)), source_(source) {}

  size_t size() const override { return data_->size(); }

  std::string column_info() const override {
    return std::string(source_ ? "InternalEdgeSourceColumn["
                               : "InternalEdgeDestinationColumn[") +
           std::to_string(size()) + "]";
  }

  VertexColumnType vertex_column_type() const override {
    return VertexColumnType::kMultiple;
  }

  VertexRecord get_vertex(size_t index) const override {
    return data_->get_vertex(index, source_);
  }

  bool is_optional() const override { return false; }
  bool has_value(size_t) const override { return true; }

  std::set<label_t> get_labels_set() const override {
    return data_->labels(source_);
  }

  const std::shared_ptr<const InternalEdgePartitionedData>& data() const {
    return data_;
  }

  bool is_source() const { return source_; }

 private:
  std::shared_ptr<const InternalEdgePartitionedData> data_;
  bool source_;
};

}  // namespace neug::execution
