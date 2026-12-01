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

#include "neug/transaction/update_transaction.h"
#include "neug/execution/utils/fill_writeback_recorder.h"
#include "neug/transaction/arrow_batch_values.h"

#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/fill_maintenance_profiler.h"

#include <glog/logging.h>
#include <cstdint>

#include <algorithm>
#include <atomic>
#include <bit>
#include <chrono>
#include <filesystem>
#include <limits>
#include <ostream>
#include <optional>
#include <set>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <flat_hash_map.hpp>
#include "neug/common/extra_type_info.h"
#include "neug/execution/common/types/graph_types.h"
#include "neug/fill/config.h"
#include "neug/storages/csr/csr_base.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/storages/file_names.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/storages/graph/schema.h"
#include "neug/transaction/transaction_utils.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/wal.h"
#include "neug/utils/allocators.h"
#include "neug/utils/file_utils.h"
#include "neug/utils/id_indexer.h"
#include "neug/utils/likely.h"
#include "neug/utils/property/column.h"
#include "neug/utils/property/table.h"
#include "neug/utils/property/types.h"
#include "neug/utils/serialization/out_archive.h"
#include "parallel-hashmap/parallel_hashmap/phmap.h"

namespace neug {

namespace {
// Reuse storage only after a transaction has completed or rolled back. Taking
// the buffer removes it from the thread-local slot, so nested transactions
// cannot share live redo bytes. Keep only modest payloads; larger transactions
// retain their ordinary allocation lifetime. The archive's growth capacity
// may exceed this payload limit, but no graph or transaction state is cached.
struct UpdateRedoScratch {
  InArchive archive;
  size_t payload_bytes{0};
};

UpdateRedoScratch& UpdateRedoBuffer() {
  static thread_local UpdateRedoScratch scratch;
  return scratch;
}

// Source-query maintenance must observe completed mutations and participate in
// the same undo log. Nested maintenance writes share the registry's reentry
// guard.
struct RefreshSourceAfterMutation {
  UpdateTransaction& transaction;
  FillIndexMaintenanceRegistry* registry;
  int exceptions;
  bool force;
  static auto& depths() {
    static thread_local std::unordered_map<UpdateTransaction*, size_t> value;
    return value;
  }
  RefreshSourceAfterMutation(UpdateTransaction& txn,
                             FillIndexMaintenanceRegistry* reg,
                             bool force_refresh = true)
      : transaction(txn),
        registry(reg),
        exceptions(std::uncaught_exceptions()),
        force(force_refresh) {
    ++depths()[&transaction];
  }
  ~RefreshSourceAfterMutation() noexcept(false) {
    auto& depth = depths().at(&transaction);
    const bool outer = --depth == 0;
    if (outer)
      depths().erase(&transaction);
    if (outer && registry && transaction.timestamp() != INVALID_TIMESTAMP &&
        exceptions == std::uncaught_exceptions())
      registry->RefreshSourceQueries(
          transaction.graph(), transaction.timestamp(),
          transaction.getAllocator(), &transaction, force);
  }
};

const void* GetEdgePropertyDataAtOffset(PropertyGraph& graph, timestamp_t ts,
                                        label_t src_label, label_t dst_label,
                                        label_t edge_label, vid_t src,
                                        int32_t oe_offset) {
  auto edges = graph.GetGenericOutgoingGraphView(
                        src_label, dst_label, edge_label, ts)
                   .get_edges(src);
  for (auto it = edges.begin(); it != edges.end(); ++it) {
    if (it.get_offset() == oe_offset) {
      return it.get_data_ptr();
    }
  }
  return nullptr;
}

std::pair<timestamp_t, timestamp_t> EdgeTimestampPreimage(
    PropertyGraph& graph, timestamp_t ts, label_t src_label, label_t dst_label,
    label_t edge_label, vid_t src, vid_t dst, int32_t oe_offset,
    int32_t ie_offset) {
  const auto at = [](const NbrList& edges, int32_t offset, vid_t neighbor) {
    if (offset < 0 || edges.cfg.stride <= 0 || edges.start_ptr == edges.end_ptr)
      THROW_RUNTIME_ERROR("Invalid edge offset while recording timestamp preimage");
    const auto* begin = static_cast<const char*>(edges.start_ptr);
    const auto* end = static_cast<const char*>(edges.end_ptr);
    if (static_cast<size_t>(offset) >= static_cast<size_t>((end - begin) / edges.cfg.stride))
      THROW_RUNTIME_ERROR("Edge offset out of range while recording timestamp preimage");
    NbrIterator edge;
    edge.init(begin + static_cast<size_t>(offset) * edges.cfg.stride,
              edges.end_ptr, edges.cfg, edges.timestamp, edges.start_ptr);
    if (edge == edges.end() || edge.get_offset() != offset || edge.get_vertex() != neighbor)
      THROW_RUNTIME_ERROR("Edge identity changed while recording timestamp preimage");
    const auto* timestamp = edge.get_timestamp_ptr();
    return timestamp ? *timestamp : timestamp_t{0};
  };
  return {at(graph.GetGenericOutgoingGraphView(src_label, dst_label, edge_label, ts).get_edges(src),
             oe_offset, dst),
          at(graph.GetGenericIncomingGraphView(dst_label, src_label, edge_label, ts).get_edges(dst),
             ie_offset, src)};
}

// Match duplicate bundled edges by their rank among equal payloads. A fuzzy
// lookup always picks the first equal edge and can update/delete the same
// incoming CSR entry twice when a batch contains parallel edges.
int32_t ResolveIncomingOffset(PropertyGraph& graph, timestamp_t ts,
                             label_t srcLabel, label_t dstLabel, label_t edgeLabel,
                             vid_t src, vid_t dst, int32_t outgoingOffset) {
  auto outgoing = graph.GetGenericOutgoingGraphView(srcLabel, dstLabel, edgeLabel, ts).get_edges(src);
  auto incoming = graph.GetGenericIncomingGraphView(dstLabel, srcLabel, edgeLabel, ts).get_edges(dst);
  NbrIterator target;
  const auto* begin = static_cast<const char*>(outgoing.start_ptr);
  const auto* end = static_cast<const char*>(outgoing.end_ptr);
  if (!begin || outgoing.cfg.stride <= 0 || outgoingOffset < 0 ||
      size_t(outgoingOffset) >= size_t((end - begin) / outgoing.cfg.stride))
    THROW_RUNTIME_ERROR("Cannot locate outgoing edge for property/undo maintenance");
  target.init(begin + size_t(outgoingOffset) * outgoing.cfg.stride, outgoing.end_ptr,
              outgoing.cfg, outgoing.timestamp, outgoing.start_ptr);
  if (target == outgoing.end() || target.get_offset() != outgoingOffset || target.get_vertex() != dst)
    THROW_RUNTIME_ERROR("Cannot locate outgoing edge for property/undo maintenance");
  const auto propertyCount = graph.schema().get_edge_schema(srcLabel, dstLabel, edgeLabel)->properties.size();
  const bool unbundled = propertyCount != 0 &&
      !graph.GetEdgeDataAccessor(srcLabel, dstLabel, edgeLabel, 0).is_bundled();
  if (unbundled && incoming.start_ptr && incoming.cfg.stride > 0 && incoming.start_ptr != incoming.end_ptr) {
    // Inserted row-backed edges normally occupy the last incoming slot. The
    // shared row ID proves its identity even with equal parallel payloads;
    // concurrent insertion or another layout retains the exact search below.
    NbrIterator tail;
    tail.init(static_cast<const char*>(incoming.end_ptr) - incoming.cfg.stride,
              incoming.end_ptr, incoming.cfg, incoming.timestamp, incoming.start_ptr);
    if (tail != incoming.end() && tail.get_vertex() == src &&
        *static_cast<const size_t*>(tail.get_data_ptr()) == *static_cast<const size_t*>(target.get_data_ptr()))
      return tail.get_offset();
  }
  auto samePayload = [&](const NbrIterator& candidate) {
    // Unbundled CSRs share a stable property-row id. Updating that row only
    // changes the outgoing timestamp, so timestamps cannot join the two CSRs.
    if (unbundled)
      return *static_cast<const size_t*>(candidate.get_data_ptr()) ==
             *static_cast<const size_t*>(target.get_data_ptr());
    if (candidate.get_timestamp() != target.get_timestamp())
      return false;
    for (size_t prop = 0; prop < propertyCount; ++prop) {
      auto accessor = graph.GetEdgeDataAccessor(srcLabel, dstLabel, edgeLabel, prop);
      const auto candidateValue = accessor.get_data(candidate);
      const auto targetValue = accessor.get_data(target);
      // Match physical floating payloads, not SQL/IEEE equality: NaN is not
      // equal to itself, and different NaN payloads must not share a rank.
      if (candidateValue.type() == DataTypeId::kFloat) {
        if (std::bit_cast<uint32_t>(candidateValue.as_float()) !=
            std::bit_cast<uint32_t>(targetValue.as_float()))
          return false;
      } else if (candidateValue.type() == DataTypeId::kDouble) {
        if (std::bit_cast<uint64_t>(candidateValue.as_double()) !=
            std::bit_cast<uint64_t>(targetValue.as_double()))
          return false;
      } else if (!(candidateValue == targetValue)) {
        return false;
      }
    }
    return true;
  };
  size_t rank = 0;
  for (auto it = outgoing.begin(); it != outgoing.end(); ++it) {
    if (it.get_offset() == outgoingOffset)
      break;
    if (it.get_vertex() == dst && samePayload(it))
      ++rank;
  }
  for (auto it = incoming.begin(); it != incoming.end(); ++it)
    if (it.get_vertex() == src && samePayload(it)) {
      if (rank == 0)
        return it.get_offset();
      --rank;
    }
  THROW_RUNTIME_ERROR("Cannot locate matching incoming edge for property/undo maintenance");
}

EdgeOccurrenceRedo MakeEdgeOccurrenceRedo(
    PropertyGraph& graph, timestamp_t ts, label_t src_label, label_t dst_label,
    label_t edge_label, vid_t src, vid_t dst, int32_t oe_offset,
    int32_t ie_offset) {
  const auto ordinal = [](const auto& adjacent, vid_t endpoint,
                          int32_t offset) -> uint64_t {
    uint64_t rank = 0;
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      if (it.get_vertex() != endpoint) continue;
      if (it.get_offset() == offset) return rank;
      ++rank;
    }
    THROW_RUNTIME_ERROR("Cannot locate visible edge occurrence for WAL");
  };
  auto outgoing = graph.GetGenericOutgoingGraphView(
      src_label, dst_label, edge_label, ts).get_edges(src);
  auto incoming = graph.GetGenericIncomingGraphView(
      dst_label, src_label, edge_label, ts).get_edges(dst);
  return {src_label, graph.GetOid(src_label, src, ts),
          dst_label, graph.GetOid(dst_label, dst, ts), edge_label,
          ordinal(outgoing, dst, oe_offset), ordinal(incoming, src, ie_offset)};
}

// [merge] WAL occurrence ordinals for a batch of existing edges, with one scan
// per distinct source and destination instead of two list scans per edge
// (BI4: every derived Forum -> Country delete rescanned the country's whole
// incoming list). Only edges whose endpoint pair occurs once in the batch get
// an entry: an ordinal counts same-pair edges only, so the batch's other
// deletions, which run between the per-edge WAL records, cannot shift it.
// Other edges, and any edge the scans do not see, keep MakeEdgeOccurrenceRedo.
std::vector<std::optional<EdgeOccurrenceRedo>> BatchEdgeOccurrenceRedo(
    PropertyGraph& graph, timestamp_t ts, label_t src_label, label_t dst_label,
    label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>>& edges) {
  std::vector<std::optional<EdgeOccurrenceRedo>> result(edges.size());
  if (edges.size() < 2) return result;
  const auto key = [](uint32_t high, uint32_t low) { return (uint64_t(high) << 32) | low; };
  phmap::flat_hash_map<uint64_t, uint32_t> pair_count;
  pair_count.reserve(edges.size());
  for (const auto& [src, dst, oe, ie] : edges) ++pair_count[key(src, dst)];
  const auto single = [&](uint64_t pair) {
    const auto found = pair_count.find(pair);
    return found != pair_count.end() && found->second == 1;
  };
  phmap::flat_hash_map<uint64_t, size_t> by_outgoing, by_incoming;
  phmap::flat_hash_set<vid_t> sources, destinations;
  for (size_t i = 0; i < edges.size(); ++i) {
    const auto& [src, dst, oe, ie] = edges[i];
    if (oe < 0 || ie < 0 || !single(key(src, dst))) continue;
    by_outgoing.emplace(key(src, uint32_t(oe)), i);
    by_incoming.emplace(key(dst, uint32_t(ie)), i);
    sources.insert(src);
    destinations.insert(dst);
  }
  std::vector<std::optional<uint64_t>> outgoing_rank(edges.size()), incoming_rank(edges.size());
  phmap::flat_hash_map<uint64_t, uint64_t> ranks;
  const auto outgoing = graph.GetGenericOutgoingGraphView(src_label, dst_label, edge_label, ts);
  for (auto src : sources) {
    const auto adjacent = outgoing.get_edges(src);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      const auto pair = key(src, it.get_vertex());
      if (!single(pair)) continue;
      const auto rank = ranks[pair]++;
      const auto found = by_outgoing.find(key(src, uint32_t(it.get_offset())));
      if (found != by_outgoing.end() && std::get<1>(edges[found->second]) == it.get_vertex())
        outgoing_rank[found->second] = rank;
    }
  }
  // One visible outgoing slot for the pair means one visible incoming slot
  // at this timestamp (see UpdateEdgePropertyBatch): incoming ordinal zero.
  phmap::flat_hash_set<vid_t> scan_destinations;
  for (size_t i = 0; i < edges.size(); ++i) {
    if (!outgoing_rank[i]) continue;
    const auto& [src, dst, oe, ie] = edges[i];
    const auto found = ranks.find(key(src, dst));
    if (found != ranks.end() && found->second == 1)
      incoming_rank[i] = 0;
    else
      scan_destinations.insert(dst);
  }
  ranks.clear();
  const auto incoming = graph.GetGenericIncomingGraphView(dst_label, src_label, edge_label, ts);
  for (auto dst : scan_destinations) {
    const auto adjacent = incoming.get_edges(dst);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      const auto pair = key(it.get_vertex(), dst);
      if (!single(pair)) continue;
      const auto rank = ranks[pair]++;
      const auto found = by_incoming.find(key(dst, uint32_t(it.get_offset())));
      if (found != by_incoming.end() && std::get<0>(edges[found->second]) == it.get_vertex() &&
          !incoming_rank[found->second])
        incoming_rank[found->second] = rank;
    }
  }
  for (size_t i = 0; i < edges.size(); ++i) {
    if (!outgoing_rank[i] || !incoming_rank[i]) continue;
    const auto& [src, dst, oe, ie] = edges[i];
    result[i] = EdgeOccurrenceRedo{src_label, graph.GetOid(src_label, src, ts),
                                   dst_label, graph.GetOid(dst_label, dst, ts), edge_label,
                                   *outgoing_rank[i], *incoming_rank[i]};
  }
  return result;
}

std::pair<int32_t, int32_t> ResolveWalEdgeOccurrence(
    PropertyGraph& graph, timestamp_t ts, const EdgeOccurrenceRedo& edge,
    vid_t src, vid_t dst) {
  const auto offset = [](const auto& adjacent, vid_t endpoint,
                         uint64_t rank) -> int32_t {
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      if (it.get_vertex() != endpoint) continue;
      if (rank == 0) return it.get_offset();
      --rank;
    }
    THROW_STORAGE_EXCEPTION("Missing visible edge occurrence during WAL replay");
  };
  auto outgoing = graph.GetGenericOutgoingGraphView(
      edge.src_label, edge.dst_label, edge.edge_label, ts).get_edges(src);
  auto incoming = graph.GetGenericIncomingGraphView(
      edge.dst_label, edge.src_label, edge.edge_label, ts).get_edges(dst);
  return {offset(outgoing, dst, edge.outgoing_ordinal),
          offset(incoming, src, edge.incoming_ordinal)};
}

EdgeChange MakeEdgeChange(PropertyGraph& graph, timestamp_t ts,
                          EdgeChangeKind kind, label_t edge_label,
                          label_t src_label, label_t dst_label, vid_t src,
                          vid_t dst, int32_t oe_offset, int32_t ie_offset,
                          uint64_t event_id,
                          std::vector<Property> property_image = {}) {
  EdgeChange change;
  change.kind = kind;
  change.identity = {edge_label, src_label, dst_label, src, dst, oe_offset,
                     ie_offset};
  change.propertyData = GetEdgePropertyDataAtOffset(
      graph, ts, src_label, dst_label, edge_label, src, oe_offset);
  change.propertyImage = std::move(property_image);
  change.eventId = event_id;
  return change;
}

}  // namespace

std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>>
fetch_edges_related_to_vertex_from_view(const std::vector<DataType>& props,
                                        const GenericView& oe,
                                        const GenericView& ie, vid_t lid,
                                        bool is_src, timestamp_t ts) {
  std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>> related_edges;
  if (is_src) {
    NbrList nbr_list = oe.get_edges(lid);
    auto stride = nbr_list.cfg.stride;
    auto start_ptr = static_cast<const char*>(nbr_list.start_ptr);
    for (auto it = nbr_list.begin(); it != nbr_list.end(); ++it) {
      if (it.get_timestamp() > ts) {
        continue;
      }
      auto oe_offset =
          (static_cast<const char*>(it.get_nbr_ptr()) - start_ptr) / stride;
      vid_t dst_lid = it.get_vertex();
      int32_t ie_offset = neug::search_other_offset_with_cur_offset(
          oe, ie, lid, dst_lid, oe_offset, props);
      related_edges.emplace_back(lid, dst_lid, oe_offset, ie_offset);
    }
  } else {
    NbrList nbr_list = ie.get_edges(lid);
    auto stride = nbr_list.cfg.stride;
    auto start_ptr = static_cast<const char*>(nbr_list.start_ptr);
    for (auto it = nbr_list.begin(); it != nbr_list.end(); ++it) {
      if (it.get_timestamp() > ts) {
        continue;
      }
      auto ie_offset =
          (static_cast<const char*>(it.get_nbr_ptr()) - start_ptr) / stride;
      vid_t src_lid = it.get_vertex();
      int32_t oe_offset = neug::search_other_offset_with_cur_offset(
          ie, oe, lid, src_lid, ie_offset, props);
      related_edges.emplace_back(src_lid, lid, oe_offset, ie_offset);
    }
  }
  return related_edges;
}

std::unordered_map<uint32_t,
                   std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>>>
fetch_edges_related_to_vertex(UpdateTransaction& txn, label_t v_label,
                              vid_t lid, timestamp_t ts) {
  std::unordered_map<uint32_t,
      std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>>> related;
  const auto& schema = txn.schema();
  auto append = [&](label_t srcLabel, label_t dstLabel, label_t edgeLabel,
                    vid_t src, std::optional<vid_t> requiredDst) {
    auto edges = txn.GetGenericOutgoingGraphView(srcLabel, dstLabel, edgeLabel).get_edges(src);
    auto& result = related[schema.generate_edge_label(srcLabel, dstLabel, edgeLabel)];
    for (auto it = edges.begin(); it != edges.end(); ++it) {
      if (requiredDst && it.get_vertex() != *requiredDst)
        continue;
      const auto dst = it.get_vertex();
      result.emplace_back(src, dst, it.get_offset(), ResolveIncomingOffset(
          txn.graph(), ts, srcLabel, dstLabel, edgeLabel, src, dst, it.get_offset()));
    }
  };
  for (label_t other = 0; other < schema.vertex_label_frontier(); ++other) {
    if (!schema.vertex_label_valid(other))
      continue;
    for (label_t edge = 0; edge < schema.edge_label_frontier(); ++edge) {
      if (!schema.edge_label_valid(edge))
        continue;
      if (schema.exist(v_label, other, edge))
        append(v_label, other, edge, lid, std::nullopt);
      if (schema.exist(other, v_label, edge)) {
        std::unordered_set<vid_t> sources;
        auto incoming = txn.GetGenericIncomingGraphView(v_label, other, edge).get_edges(lid);
        for (auto it = incoming.begin(); it != incoming.end(); ++it)
          sources.insert(it.get_vertex());
        for (vid_t source : sources)
          append(other, v_label, edge, source, lid);
      }
    }
  }
  for (auto& [table, edges] : related) {
    std::sort(edges.begin(), edges.end());
    edges.erase(std::unique(edges.begin(), edges.end()), edges.end());
  }
  return related;
}

UpdateTransaction::UpdateTransaction(PropertyGraph& graph, Allocator& alloc,
                                     IWalWriter& logger, IVersionManager& vm,
                                     execution::LocalQueryCache& cache,
                                     timestamp_t timestamp,
                                     FillIndexMaintenanceRegistry* fillRegistry)
    : graph_(graph),
      alloc_(alloc),
      logger_(logger),
      vm_(vm),
      pipeline_cache_(cache),
      timestamp_(timestamp),
      op_num_(0),
      fill_registry_(fillRegistry) {
  auto& scratch = UpdateRedoBuffer();
  arc_ = std::move(scratch.archive);
  scratch.payload_bytes = 0;
  arc_.Resize(sizeof(WalHeader));
}

UpdateTransaction::~UpdateTransaction() { Abort(); }

timestamp_t UpdateTransaction::timestamp() const { return timestamp_; }

bool UpdateTransaction::Commit() {
  if (timestamp_ == INVALID_TIMESTAMP) {
    return true;
  }
  if (op_num_ == 0) {
    release();
    return true;
  }

  if (fill_registry_)
    fill_registry_->RefreshSourceQueries(graph_, timestamp_, alloc_, this,
                                         true);
  auto* header = reinterpret_cast<WalHeader*>(arc_.GetBuffer());
  header->length = arc_.GetSize() - sizeof(WalHeader);
  header->type = 1;
  header->timestamp = timestamp_;
  if (!logger_.append(arc_.GetBuffer(), arc_.GetSize())) {
    LOG(ERROR) << "Failed to append wal log";
    Abort();
    return false;
  }

  const bool compacted_schema =
      !deleted_edge_labels_.empty() || !deleted_vertex_labels_.empty() ||
      !deleted_edge_properties_.empty() ||
      std::any_of(deleted_vertex_properties_.begin(),
                  deleted_vertex_properties_.end(),
                  [](const auto& names) { return !names.empty(); });
  // Should delete edge types before vertex types
  applyEdgeTypeDeletions();
  applyVertexTypeDeletions();
  // Apply properties deletions after type deletions
  applyVertexPropDeletion();
  applyEdgePropDeletion();
  invalidate_query_cache_if_needed();
  if (compacted_schema) {
    // Physical column deletion renumbers slots. Rebind source pipelines to
    // the final layout after the pre-commit validation used the soft schema.
    pipeline_cache_.clearGlobalCache(graph_.schema().to_yaml().value());
    if (fill_registry_)
      fill_registry_->Rebuild();
  }
  release();
  return true;
}

void UpdateTransaction::Abort() {
  // Commit/release consumes this transaction. Its destructor must not
  // invalidate indexes after releasing the exclusive update timestamp.
  if (timestamp_ == INVALID_TIMESTAMP) return;
  revert_changes();
  if (fill_registry_)
    fill_registry_->InvalidateSourceQueries();
  release();
}

void UpdateTransaction::revert_changes() {
  while (!undo_logs_.empty()) {
    auto& log = undo_logs_.top();
    log->Undo(graph_, timestamp_);
    undo_logs_.pop();
  }
}

Status UpdateTransaction::CreateVertexType(
    const std::string& name,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    const std::vector<std::string>& primary_key_names, bool error_on_conflict) {
  if (graph_.schema().contains_vertex_label(name)) {
    LOG(ERROR) << "Vertex type " << name << " already exists.";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + name + " already exists.");
    } else {
      return Status::OK();
    }
  }
  {
    CreateVertexTypeRedo::Serialize(arc_, name, properties, primary_key_names);
    op_num_ += 1;
  }
  { undo_logs_.push(std::make_unique<CreateVertexTypeUndo>(name)); }
  auto status = graph_.CreateVertexType(name, properties, primary_key_names,
                                        error_on_conflict);

  if (!status.ok()) {
    LOG(ERROR) << "Failed to create vertex type " << name << ": "
               << status.ToString();
    undo_logs_.pop();
    return status;
  }
  auto label_id = graph_.schema().get_vertex_label_id(name);
  if (deleted_vertex_labels_.find(label_id) != deleted_vertex_labels_.end()) {
    deleted_vertex_labels_.erase(label_id);
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::CreateEdgeType(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    bool error_on_conflict, EdgeStrategy oe_edge_strategy,
    EdgeStrategy ie_edge_strategy) {
  if (graph_.schema().exist(src_type, dst_type, edge_type)) {
    LOG(ERROR) << "Edge type " << edge_type << " already exists between "
               << src_type << " and " << dst_type << ".";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " already exists between " +
                        src_type + " and " + dst_type + ".");
    } else {
      return Status::OK();
    }
  }
  {
    CreateEdgeTypeRedo::Serialize(arc_, src_type, dst_type, edge_type,
                                  properties, oe_edge_strategy,
                                  ie_edge_strategy);
    op_num_ += 1;
  }
  {
    undo_logs_.push(
        std::make_unique<CreateEdgeTypeUndo>(src_type, dst_type, edge_type));
  }
  auto status = graph_.CreateEdgeType(src_type, dst_type, edge_type, properties,
                                      true, oe_edge_strategy, ie_edge_strategy);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to create edge type " << edge_type << " between "
               << src_type << " and " << dst_type << ": " << status.ToString();
    undo_logs_.pop();
    return status;
  }
  auto src_label_id = graph_.schema().get_vertex_label_id(src_type);
  auto dst_label_id = graph_.schema().get_vertex_label_id(dst_type);
  auto edge_label_id = graph_.schema().get_edge_label_id(edge_type);
  if (deleted_edge_labels_.find(
          std::make_tuple(src_label_id, dst_label_id, edge_label_id)) !=
      deleted_edge_labels_.end()) {
    deleted_edge_labels_.erase(
        std::make_tuple(src_label_id, dst_label_id, edge_label_id));
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::AddVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  if (!graph_.schema().contains_vertex_label(vertex_type_name)) {
    LOG(ERROR) << "Vertex type " << vertex_type_name << " does not exist.";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + vertex_type_name + " does not exist.");
    } else {
      return Status::OK();
    }
  }
  label_t v_label = graph_.schema().get_vertex_label_id(vertex_type_name);
  auto existing = graph_.schema().get_vertex_property_names(v_label);
  auto additions = add_properties;
  if (!error_on_conflict)
    std::erase_if(additions, [&](const auto& property) {
      return std::find(existing.begin(), existing.end(),
                       std::get<1>(property)) != existing.end();
    });
  for (const auto& property : additions)
    if (std::get<0>(property).id() != std::get<2>(property).type())
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Default property type mismatch");
  if (additions.empty())
    return Status::OK();
  {
    AddVertexPropertiesRedo::Serialize(arc_, vertex_type_name, additions);
    op_num_ += 1;
  }
  {
    std::vector<std::string> add_property_names;
    for (const auto& prop : additions) {
      add_property_names.push_back(std::get<1>(prop));
    }
    undo_logs_.push(
        std::make_unique<AddVertexPropUndo>(v_label, add_property_names));
  }
  auto status = graph_.AddVertexProperties(vertex_type_name, additions,
                                           error_on_conflict);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to add properties to vertex type " << vertex_type_name
               << ": " << status.ToString();
    undo_logs_.pop();
    return status;
  }
  if (deleted_vertex_properties_.size() > v_label) {
    for (const auto& prop : additions) {
      if (deleted_vertex_properties_[v_label].find(std::get<1>(prop)) !=
          deleted_vertex_properties_[v_label].end()) {
        deleted_vertex_properties_[v_label].erase(std::get<1>(prop));
      }
    }
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::AddEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  if (!graph_.schema().exist(src_type, dst_type, edge_type)) {
    LOG(ERROR) << "Edge type " << edge_type << " does not exist between "
               << src_type << " and " << dst_type << ".";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " does not exist between " +
                        src_type + " and " + dst_type + ".");
    } else {
      return Status::OK();
    }
  }
  auto src_label_id = graph_.schema().get_vertex_label_id(src_type);
  auto dst_label_id = graph_.schema().get_vertex_label_id(dst_type);
  auto edge_label_id = graph_.schema().get_edge_label_id(edge_type);
  auto existing = graph_.schema().get_edge_property_names(
      src_label_id, dst_label_id, edge_label_id);
  auto additions = add_properties;
  if (!error_on_conflict)
    std::erase_if(additions, [&](const auto& property) {
      return std::find(existing.begin(), existing.end(),
                       std::get<1>(property)) != existing.end();
    });
  for (const auto& property : additions)
    if (std::get<0>(property).id() != std::get<2>(property).type())
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Default property type mismatch");
  if (additions.empty())
    return Status::OK();
  {
    AddEdgePropertiesRedo::Serialize(arc_, src_type, dst_type, edge_type,
                                     additions);
    op_num_ += 1;
  }
  {
    std::vector<std::string> add_property_names;
    for (const auto& prop : additions) {
      add_property_names.push_back(std::get<1>(prop));
    }
    undo_logs_.push(std::make_unique<AddEdgePropUndo>(
        src_label_id, dst_label_id, edge_label_id, add_property_names));
  }
  auto status = graph_.AddEdgeProperties(src_type, dst_type, edge_type,
                                         additions, error_on_conflict);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to add properties to edge type " << edge_type
               << " between " << src_type << " and " << dst_type << ": "
               << status.ToString();
    undo_logs_.pop();
    return status;
  }
  auto index = graph_.schema().generate_edge_label(src_label_id, dst_label_id,
                                                   edge_label_id);
  if (deleted_edge_properties_.find(index) != deleted_edge_properties_.end()) {
    for (const auto& prop : additions) {
      if (deleted_edge_properties_[index].find(std::get<1>(prop)) !=
          deleted_edge_properties_[index].end()) {
        deleted_edge_properties_[index].erase(std::get<1>(prop));
      }
    }
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::RenameVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  if (fill_registry_ && graph_.schema().contains_vertex_label(vertex_type_name)) for (const auto& property : rename_properties) {
    const auto label = graph_.schema().get_vertex_label_id(vertex_type_name);
    fill_registry_->AssertStagedVertexPropertyAllowed(graph_.schema(), label, property.first);
    fill_registry_->AssertStagedVertexPropertyAllowed(graph_.schema(), label, property.second);
  }

  if (!graph_.schema().contains_vertex_label(vertex_type_name)) {
    LOG(ERROR) << "Vertex type " << vertex_type_name << " does not exist.";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + vertex_type_name + " does not exist.");
    } else {
      return Status::OK();
    }
  }
  label_t v_label = graph_.schema().get_vertex_label_id(vertex_type_name);
  ENSURE_VERTEX_LABEL_NOT_DELETED(v_label);
  for (const auto& [old_name, _] : rename_properties) {
    ENSURE_VERTEX_PROPERTY_NOT_DELETED(v_label, old_name);
  }
  {
    RenameVertexPropertiesRedo::Serialize(arc_, vertex_type_name,
                                          rename_properties);
    op_num_ += 1;
  }
  {
    undo_logs_.push(
        std::make_unique<RenameVertexPropUndo>(v_label, rename_properties));
  }
  auto status = graph_.RenameVertexProperties(
      vertex_type_name, rename_properties, error_on_conflict);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to rename properties of vertex type "
               << vertex_type_name << ": " << status.ToString();
    undo_logs_.pop();
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::RenameEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  if (fill_registry_ && graph_.schema().exist(src_type, dst_type, edge_type)) for (const auto& property : rename_properties) {
    fill_registry_->AssertStagedEdgePropertyAllowed(graph_.schema(), graph_.schema().get_edge_label_id(edge_type),
        graph_.schema().get_vertex_label_id(src_type), graph_.schema().get_vertex_label_id(dst_type), property.first);
    fill_registry_->AssertStagedEdgePropertyAllowed(graph_.schema(), graph_.schema().get_edge_label_id(edge_type),
        graph_.schema().get_vertex_label_id(src_type), graph_.schema().get_vertex_label_id(dst_type), property.second);
  }

  if (!graph_.schema().exist(src_type, dst_type, edge_type)) {
    LOG(ERROR) << "Edge type " << edge_type << " does not exist between "
               << src_type << " and " << dst_type << ".";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " does not exist between " +
                        src_type + " and " + dst_type + ".");
    } else {
      return Status::OK();
    }
  }
  auto src_label_id = graph_.schema().get_vertex_label_id(src_type);
  auto dst_label_id = graph_.schema().get_vertex_label_id(dst_type);
  auto edge_label_id = graph_.schema().get_edge_label_id(edge_type);
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label_id);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label_id);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label_id, dst_label_id, edge_label_id);
  for (const auto& [old_name, _] : rename_properties) {
    auto index = graph_.schema().generate_edge_label(src_label_id, dst_label_id,
                                                     edge_label_id);
    ENSURE_EDGE_PROPERTY_NOT_DELETED(index, old_name);
  }
  {
    RenameEdgePropertiesRedo::Serialize(arc_, src_type, dst_type, edge_type,
                                        rename_properties);
    op_num_ += 1;
  }
  {
    undo_logs_.push(std::make_unique<RenameEdgePropUndo>(
        src_label_id, dst_label_id, edge_label_id, rename_properties));
  }
  auto status = graph_.RenameEdgeProperties(
      src_type, dst_type, edge_type, rename_properties, error_on_conflict);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to rename properties of edge type " << edge_type
               << " between " << src_type << " and " << dst_type << ": "
               << status.ToString();
    undo_logs_.pop();
  }
  schema_changed_ = true;
  return status;
}

Status UpdateTransaction::DeleteVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  // Removing any column can renumber a staged source property.
  if (fill_registry_ && graph_.schema().contains_vertex_label(vertex_type_name)) fill_registry_->AssertStagedVertexMutationAllowed(graph_.schema().get_vertex_label_id(vertex_type_name));
  if (fill_registry_ && graph_.schema().contains_vertex_label(vertex_type_name)) for (const auto& property : delete_properties)
    fill_registry_->AssertStagedVertexPropertyAllowed(graph_.schema(), graph_.schema().get_vertex_label_id(vertex_type_name), property);

  if (!graph_.schema().contains_vertex_label(vertex_type_name)) {
    LOG(ERROR) << "Vertex type " << vertex_type_name << " does not exist.";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + vertex_type_name + " does not exist.");
    } else {
      return Status::OK();
    }
  }
  auto removals = delete_properties;
  if (!error_on_conflict)
    std::erase_if(removals, [&](const auto& name) {
      return !graph_.schema().vertex_has_property(vertex_type_name, name);
    });
  if (removals.empty())
    return Status::OK();
  label_t v_label = graph_.schema().get_vertex_label_id(vertex_type_name);
  for (auto& prop_name : removals) {
    ENSURE_VERTEX_PROPERTY_NOT_DELETED(v_label, prop_name);
    if (!graph_.schema().vertex_has_property(vertex_type_name, prop_name)) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Property [" + prop_name + "] does not exist in vertex [" +
                        vertex_type_name + "].");
    }
  }
  {
    DeleteVertexPropertiesRedo::Serialize(arc_, vertex_type_name, removals);
    op_num_ += 1;
  }
  {
    undo_logs_.push(std::make_unique<DeleteVertexPropUndo>(v_label, removals));
  }
  graph_.mutable_schema().DeleteVertexProperties(vertex_type_name, removals,
                                                 true);
  if (deleted_vertex_properties_.size() <= v_label) {
    deleted_vertex_properties_.resize(v_label + 1);
  }
  for (const auto& prop_name : removals) {
    deleted_vertex_properties_[v_label].emplace(prop_name);
  }
  schema_changed_ = true;
  return Status::OK();
}

Status UpdateTransaction::DeleteEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  // Removing any column can renumber a staged source property.
  if (fill_registry_ && graph_.schema().exist(src_type, dst_type, edge_type)) fill_registry_->AssertStagedEdgeMutationAllowed(graph_.schema().get_edge_label_id(edge_type),
      graph_.schema().get_vertex_label_id(src_type), graph_.schema().get_vertex_label_id(dst_type));
  if (fill_registry_ && graph_.schema().exist(src_type, dst_type, edge_type)) for (const auto& property : delete_properties)
    fill_registry_->AssertStagedEdgePropertyAllowed(graph_.schema(), graph_.schema().get_edge_label_id(edge_type),
        graph_.schema().get_vertex_label_id(src_type), graph_.schema().get_vertex_label_id(dst_type), property);

  if (!graph_.schema().exist(src_type, dst_type, edge_type)) {
    LOG(ERROR) << "Edge type " << edge_type << " does not exist between "
               << src_type << " and " << dst_type << ".";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " does not exist between " +
                        src_type + " and " + dst_type + ".");
    } else {
      return Status::OK();
    }
  }
  auto removals = delete_properties;
  if (!error_on_conflict)
    std::erase_if(removals, [&](const auto& name) {
      return !graph_.schema().edge_has_property(src_type, dst_type, edge_type,
                                                name);
    });
  if (removals.empty())
    return Status::OK();
  auto src_label_id = graph_.schema().get_vertex_label_id(src_type);
  auto dst_label_id = graph_.schema().get_vertex_label_id(dst_type);
  auto edge_label_id = graph_.schema().get_edge_label_id(edge_type);
  for (auto& prop_name : removals) {
    auto index = graph_.schema().generate_edge_label(src_label_id, dst_label_id,
                                                     edge_label_id);
    ENSURE_EDGE_PROPERTY_NOT_DELETED(index, prop_name);
    if (!graph_.schema().edge_has_property(src_type, dst_type, edge_type,
                                           prop_name)) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Property [" + prop_name + "] does not exist in edge [" +
                        edge_type + "] between [" + src_type + "] and [" +
                        dst_type + "].");
    }
  }
  {
    DeleteEdgePropertiesRedo::Serialize(arc_, src_type, dst_type, edge_type,
                                        removals);
    op_num_ += 1;
  }
  {
    undo_logs_.push(std::make_unique<DeleteEdgePropUndo>(
        src_label_id, dst_label_id, edge_label_id, removals));
  }
  graph_.mutable_schema().DeleteEdgeProperties(src_type, dst_type, edge_type,
                                               removals, true);
  auto index = graph_.schema().generate_edge_label(src_label_id, dst_label_id,
                                                   edge_label_id);
  if (deleted_edge_properties_.find(index) == deleted_edge_properties_.end()) {
    deleted_edge_properties_[index] = std::unordered_set<std::string>();
  }
  for (const auto& prop_name : removals) {
    deleted_edge_properties_[index].emplace(prop_name);
  }
  schema_changed_ = true;
  return Status::OK();
}

Status UpdateTransaction::DeleteVertexType(const std::string& vertex_type_name,
                                           bool error_on_conflict) {
  if (fill_registry_ && graph_.schema().contains_vertex_label(vertex_type_name)) fill_registry_->AssertStagedVertexMutationAllowed(graph_.schema().get_vertex_label_id(vertex_type_name));

  if (!graph_.schema().contains_vertex_label(vertex_type_name)) {
    LOG(ERROR) << "Vertex type " << vertex_type_name << " does not exist.";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + vertex_type_name + " does not exist.");
    } else {
      return Status::OK();
    }
  }
  label_t v_label = graph_.schema().get_vertex_label_id(vertex_type_name);
  {
    DeleteVertexTypeRedo::Serialize(arc_, vertex_type_name);
    op_num_ += 1;
  }
  { undo_logs_.push(std::make_unique<DeleteVertexTypeUndo>(vertex_type_name)); }
  if (graph_.schema().IsVertexLabelSoftDeleted(v_label)) {
    LOG(ERROR) << "Vertex type " << vertex_type_name
               << " is already deleted (soft delete).";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Vertex type " + vertex_type_name +
                        " is already deleted (soft delete).");
    } else {
      return Status::OK();
    }
  }
  graph_.mutable_schema().DeleteVertexLabel(vertex_type_name, true);
  // Mark the vertex table as deleted in this transaction
  deleted_vertex_labels_.emplace(v_label);
  auto vertex_label_num = graph_.schema().vertex_label_frontier();
  auto edge_label_num = graph_.schema().edge_label_frontier();
  for (label_t dst_label = 0; dst_label < vertex_label_num; ++dst_label) {
    if (!graph_.schema().vertex_label_valid(dst_label)) {
      continue;
    }
    for (label_t edge_label = 0; edge_label < edge_label_num; ++edge_label) {
      if (graph_.schema().exist(v_label, dst_label, edge_label)) {
        deleted_edge_labels_.emplace(
            std::make_tuple(v_label, dst_label, edge_label));
      }
      if (graph_.schema().exist(dst_label, v_label, edge_label)) {
        deleted_edge_labels_.emplace(
            std::make_tuple(dst_label, v_label, edge_label));
      }
    }
  }
  schema_changed_ = true;
  return Status::OK();
}

Status UpdateTransaction::DeleteEdgeType(const std::string& src_type,
                                         const std::string& dst_type,
                                         const std::string& edge_type,
                                         bool error_on_conflict) {
  if (fill_registry_ && graph_.schema().exist(src_type, dst_type, edge_type)) fill_registry_->AssertStagedEdgeMutationAllowed(graph_.schema().get_edge_label_id(edge_type),
      graph_.schema().get_vertex_label_id(src_type), graph_.schema().get_vertex_label_id(dst_type));

  if (!graph_.schema().exist(src_type, dst_type, edge_type)) {
    LOG(ERROR) << "Edge type " << edge_type << " does not exist between "
               << src_type << " and " << dst_type << ".";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " does not exist between " +
                        src_type + " and " + dst_type + ".");
    } else {
      return Status::OK();
    }
  }
  label_t src_label_id = graph_.schema().get_vertex_label_id(src_type);
  label_t dst_label_id = graph_.schema().get_vertex_label_id(dst_type);
  label_t edge_label_id = graph_.schema().get_edge_label_id(edge_type);
  {
    DeleteEdgeTypeRedo::Serialize(arc_, src_type, dst_type, edge_type);
    op_num_ += 1;
  }
  {
    undo_logs_.push(
        std::make_unique<DeleteEdgeTypeUndo>(src_type, dst_type, edge_type));
  }
  if (graph_.schema().IsEdgeLabelSoftDeleted(src_label_id, dst_label_id,
                                             edge_label_id)) {
    LOG(ERROR) << "Edge type " << edge_type << " between " << src_type
               << " and " << dst_type << " is already deleted (soft delete).";
    if (error_on_conflict) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge type " + edge_type + " between " + src_type +
                        " and " + dst_type +
                        " is already deleted (soft delete).");
    } else {
      return Status::OK();
    }
  }
  graph_.mutable_schema().DeleteEdgeLabel(src_label_id, dst_label_id,
                                          edge_label_id, true);
  // Mark the edge table as deleted in this transaction
  deleted_edge_labels_.emplace(
      std::make_tuple(src_label_id, dst_label_id, edge_label_id));
  schema_changed_ = true;
  return Status::OK();
}

bool UpdateTransaction::AddVertex(label_t label, const Property& oid,
                                  const std::vector<Property>& props,
                                  vid_t& vid) {
  if (fill_registry_) fill_registry_->AssertStagedVertexMutationAllowed(label);
  RefreshSourceAfterMutation refresh{*this, fill_registry_};

  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  const auto& types = graph_.schema().get_vertex_schema(label)->property_types;
  if (types.size() != props.size()) {
    return false;
  }
  int col_num = types.size();
  for (int col_i = 0; col_i != col_num; ++col_i) {
    if (props[col_i].type() != types[col_i].id()) {
      return false;
    }
  }

  const auto& v_table = graph_.get_vertex_table(label);
  if (v_table.Size() >= v_table.Capacity()) {
    size_t new_capacity =
        v_table.Size() < 4096 ? 4096 : v_table.Size() + v_table.Size() / 4;
    auto status = graph_.EnsureCapacity(label, new_capacity);
    if (!status.ok()) {
      LOG(ERROR) << "Failed to ensure space for vertex of label "
                 << graph_.schema().get_vertex_label_name(label) << ": "
                 << status.ToString();
      return false;
    }
  }

  InsertVertexRedo::Serialize(arc_, label, oid, props);
  op_num_ += 1;
  auto status = graph_.AddVertex(label, oid, props, vid, timestamp_, true);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to add vertex of label "
               << graph_.schema().get_vertex_label_name(label) << ": "
               << status.ToString();
    return false;
  }
  undo_logs_.push(std::make_unique<InsertVertexUndo>(label, vid));
  if (fill_registry_) {
    fill_registry_->OnVertexInserted(*this, label, vid);
  }
  if (fill_registry_)
    fill_registry_->NotifyVertexMutation(graph_, timestamp_, label, vid);
  return true;
}

bool UpdateTransaction::DeleteVertex(label_t label, vid_t lid) {
  if (fill_registry_) fill_registry_->AssertStagedVertexMutationAllowed(label);
  RefreshSourceAfterMutation refresh{*this, fill_registry_};

  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  if (!graph_.IsValidLid(label, lid, timestamp_)) {
    THROW_RUNTIME_ERROR("Vertex id is out of range or already deleted");
  }
  if (fill_registry_)
    fill_registry_->NotifyVertexMutation(graph_, timestamp_, label, lid);
  auto related = fetch_edges_related_to_vertex(*this, label, lid, timestamp_);
  std::vector<EdgeTableSubscription> tables;
  for (const auto& [table, edges] : related) {
    const auto [srcLabel, dstLabel, edgeLabel] =
        graph_.schema().parse_edge_label(table);
    tables.push_back({edgeLabel, srcLabel, dstLabel});
  }
  if (fill_registry_ && !tables.empty()) {
    const auto& first = tables.front();
    // Populate before using the cached dependency ordering. In particular,
    // never delete an incident carrier before its source-edge callbacks.
    fill_registry_->GetMaintainers(first.edge_label, first.src_label,
                                   first.dst_label);
    tables = fill_registry_->OrderEdgeTablesForDeletion(tables);
  }
  for (const auto& table : tables) {
    const auto srcLabel = table.src_label;
    const auto dstLabel = table.dst_label;
    const auto edgeLabel = table.edge_label;
    const auto& edges = related.at(
        graph_.schema().generate_edge_label(srcLabel, dstLabel, edgeLabel));
    for (const auto& [src, dst, oeOffset, ieOffset] : edges) {
      bool stillPresent = false;
      auto current = GetGenericOutgoingGraphView(srcLabel, dstLabel, edgeLabel)
                         .get_edges(src);
      for (auto it = current.begin(); it != current.end(); ++it)
        if (it.get_offset() == oeOffset) {
          stillPresent = true;
          break;
        }
      // A base-edge removal can already have removed a derived incident edge.
      if (stillPresent && !DeleteEdge(srcLabel, src, dstLabel, dst, edgeLabel,
                                      oeOffset, ieOffset))
        return false;
    }
  }
  if (fill_registry_) {
    fill_registry_->OnVertexDeleted(*this, label, lid);
  }
  const auto oid = graph_.GetOid(label, lid, timestamp_);
  RemoveVertexRedo::Serialize(arc_, label, oid);
  ++op_num_;
  const auto old_timestamp =
      graph_.get_vertex_table(label).get_vertex_timestamp().GetTimestamp(lid);
  undo_logs_.push(std::make_unique<RemoveVertexUndo>(label, lid, old_timestamp));
  auto status = graph_.DeleteVertex(label, lid, timestamp_);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to delete vertex of label "
               << graph_.schema().get_vertex_label_name(label) << ": "
               << status.ToString();
    undo_logs_.pop();
    return false;
  }
  return true;
}

Status UpdateTransaction::BatchDeleteVertices(label_t label,
                                                const std::vector<vid_t>& vids) {
  for (vid_t vid : vids)
    if (!DeleteVertex(label, vid))
      return Status(StatusCode::ERR_INTERNAL_ERROR, "Failed to delete vertex with FILL maintenance");
  return Status::OK();
}

std::pair<int32_t, int32_t> UpdateTransaction::InsertEdgeWithUndo(
    label_t src_label, vid_t src_lid, label_t dst_label, vid_t dst_lid,
    label_t edge_label, const std::vector<Property>& properties) {
  // Allocate and push the undo entry before changing the graph. In particular,
  // neither locating the reverse CSR entry nor allocating an undo record may
  // throw after the edge has become visible without a matching undo entry.
  auto undo = std::make_unique<InsertEdgeUndo>(
      src_label, dst_label, edge_label, src_lid, dst_lid, -1, -1);
  auto* entry = undo.get();
  undo_logs_.push(std::move(undo));
  try {
    auto offsets = graph_.AddEdgeWithOffsets(
        src_label, src_lid, dst_label, dst_lid, edge_label, properties,
        timestamp_, alloc_, true);
    entry->oe_offset = offsets.first;
    entry->ie_offset = offsets.second;
    return offsets;
  } catch (...) {
    // AddEdgeWithOffsets removes any partial insertion before it throws.
    undo_logs_.pop();
    throw;
  }
}

// TODO(zhanglei): Return NbrIterator when refactoring the GraphInterface.
bool UpdateTransaction::AddEdge(label_t src_label, vid_t src_lid,
                                label_t dst_label, vid_t dst_lid,
                                label_t edge_label,
                                const std::vector<Property>& properties) {
  if (fill_registry_) fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);

  const auto& edge_table =
      graph_.get_edge_table(src_label, dst_label, edge_label);
  if (edge_table.Size() >= edge_table.Capacity()) {
    auto new_capacity = edge_table.Size() < 4096
                            ? 4096
                            : edge_table.Size() + edge_table.Size() / 4;
    auto status =
        graph_.EnsureCapacity(src_label, dst_label, edge_label, new_capacity);
    if (!status.ok()) {
      LOG(ERROR) << "Failed to ensure space before insert edge: "
                 << status.ToString();
      return false;
    }
  }
  InsertEdgeRedo::Serialize(arc_, src_label, GetVertexId(src_label, src_lid),
                            dst_label, GetVertexId(dst_label, dst_lid),
                            edge_label, properties);
  op_num_ += 1;
  auto [oe_offset, ie_offset] = InsertEdgeWithUndo(
      src_label, src_lid, dst_label, dst_lid, edge_label, properties);
  NotifyFillMaintainers(MakeEdgeChange(
      graph_, timestamp_, EdgeChangeKind::INSERT, edge_label, src_label,
      dst_label, src_lid, dst_lid, oe_offset, ie_offset, /*event_id=*/0,
      properties));
  return true;
}

bool UpdateTransaction::DeleteEdges(label_t src_label, vid_t src_lid,
                                    label_t dst_label, vid_t dst_lid,
                                    label_t edge_label) {
  if (fill_registry_) fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);
  if (!graph_.IsValidLid(src_label, src_lid, timestamp_) ||
      !graph_.IsValidLid(dst_label, dst_lid, timestamp_)) {
    THROW_RUNTIME_ERROR(
        "Source or destination vertex id is out of range or "
        "already deleted");
  }

  auto oe_edges = GetGenericOutgoingGraphView(src_label, dst_label, edge_label)
                      .get_edges(src_lid);
  for (auto it = oe_edges.begin(); it != oe_edges.end(); ++it) {
    if (it.get_vertex() == dst_lid) {
      const auto oe_offset = it.get_offset();
      auto ie_offset = ResolveIncomingOffset(graph_, timestamp_, src_label,
          dst_label, edge_label, src_lid, dst_lid, oe_offset);
      NotifyFillMaintainers(MakeEdgeChange(
          graph_, timestamp_, EdgeChangeKind::DELETE, edge_label, src_label,
          dst_label, src_lid, dst_lid, oe_offset, ie_offset,
          /*event_id=*/0));
      // Maintainers may update columns on the carrier being removed. Replay
      // those writes while the carrier still exists, matching execution order.
      RemoveEdgeByOccurrenceRedo::Serialize(
          arc_, MakeEdgeOccurrenceRedo(graph_, timestamp_, src_label,
              dst_label, edge_label, src_lid, dst_lid, oe_offset, ie_offset));
      op_num_ += 1;
      const auto timestamps = EdgeTimestampPreimage(graph_, timestamp_, src_label,
          dst_label, edge_label, src_lid, dst_lid, oe_offset, ie_offset);
      auto status =
          graph_.DeleteEdge(src_label, src_lid, dst_label, dst_lid, edge_label,
                            oe_offset, ie_offset, timestamp_);
      if (!status.ok()) {
        LOG(ERROR) << "Failed to delete edge: " << status.ToString();
        return false;
      }
      undo_logs_.push(std::make_unique<RemoveEdgeUndo>(
          src_label, dst_label, edge_label, src_lid, dst_lid, oe_offset,
          ie_offset, timestamps.first, timestamps.second));
    }
  }

  return true;
}

bool UpdateTransaction::DeleteEdge(label_t src_label, vid_t src_lid,
                                   label_t dst_label, vid_t dst_lid,
                                   label_t edge_label, int32_t oe_offset,
                                   int32_t ie_offset) {
  if (fill_registry_) fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);
  if (!graph_.IsValidLid(src_label, src_lid, timestamp_) ||
      !graph_.IsValidLid(dst_label, dst_lid, timestamp_)) {
    THROW_RUNTIME_ERROR(
        "Source or destination vertex id is out of range or "
        "already deleted");
  }

  ie_offset = ResolveIncomingOffset(graph_, timestamp_, src_label, dst_label,
      edge_label, src_lid, dst_lid, oe_offset);
  if (fill_registry_ && !fill_registry_->GetMaintainers(edge_label, src_label, dst_label).empty())
    NotifyFillMaintainers(MakeEdgeChange(
      graph_, timestamp_, EdgeChangeKind::DELETE, edge_label, src_label,
      dst_label, src_lid, dst_lid, oe_offset, ie_offset, /*event_id=*/0));
  // As in the batch path, record the actual deletion after all maintenance
  // writes. Its occurrence rank must describe that same post-maintenance state.
  RemoveEdgeByOccurrenceRedo::Serialize(
      arc_, MakeEdgeOccurrenceRedo(graph_, timestamp_, src_label, dst_label,
          edge_label, src_lid, dst_lid, oe_offset, ie_offset));
  op_num_ += 1;
  const auto timestamps = EdgeTimestampPreimage(graph_, timestamp_, src_label,
      dst_label, edge_label, src_lid, dst_lid, oe_offset, ie_offset);
  auto status = graph_.DeleteEdge(src_label, src_lid, dst_label, dst_lid,
                                  edge_label, oe_offset, ie_offset, timestamp_);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to delete edge: " << status.ToString();
    return false;
  }
  undo_logs_.push(std::make_unique<RemoveEdgeUndo>(src_label, dst_label,
                                                   edge_label, src_lid, dst_lid,
                                                   oe_offset, ie_offset,
                                                   timestamps.first, timestamps.second));
  return true;
}

void UpdateTransaction::NotifyFillMaintainers(const EdgeChange& change) {
  if (fill_registry_ == nullptr)
    return;
  const auto& identity = change.identity;
  const bool is_insert = change.kind == EdgeChangeKind::INSERT;
  // GetMaintainers returns a value copy (thread-safe). Server path always calls
  // GetMaintainers (which may populate); the populate callback reads the
  // catalog, which is safe here because plan compilation (holding
  // ClientContext::mtx) has already completed before AddEdge/DeleteEdge
  // execution runs.
  auto maintainers = fill_registry_->GetMaintainers(
      identity.edgeLabel, identity.srcLabel, identity.dstLabel);
  maintainers = fill_registry_->OrderMaintainersForMutation(maintainers,
                                                             is_insert);
  if (maintainers.empty())
    return;
  // Benchmark instrumentation: time ONLY the maintainer callbacks so the
  // index-maintenance cost can be isolated from the DML itself.
  for (auto& m : maintainers) {
    FillMaintenanceProfiler::Callback callback_time;
    auto t0 = std::chrono::steady_clock::now();
    {
      FillWritebackScope writeback(fill_registry_, m->target_name(),
          is_insert ? FillWritebackKind::Insert : FillWritebackKind::Delete);
      if (is_insert) {
        m->OnEdgeInserted(*this, change);
      } else {
        m->OnEdgeDeleted(*this, change);
      }
    }
    fill_registry_->RecordMaintenanceTime(
        m->target_name(), is_insert,
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - t0)
            .count());
  }
}

void UpdateTransaction::NotifyFillMaintainersBatch(
    const EdgeChangeBatch& changes) {
  if (fill_registry_ == nullptr)
    return;
  if (changes.empty())
    return;
  const auto& identity = changes.front().identity;
  const bool is_insert = changes.front().kind == EdgeChangeKind::INSERT;
  auto maintainers = fill_registry_->GetMaintainers(
      identity.edgeLabel, identity.srcLabel, identity.dstLabel);
  maintainers = fill_registry_->OrderMaintainersForMutation(maintainers,
                                                             is_insert);
  if (maintainers.empty())
    return;
  // Benchmark instrumentation: time ONLY the maintainer callbacks so the
  // index-maintenance cost can be isolated from the DML itself.
  for (auto& m : maintainers) {
    FillMaintenanceProfiler::Callback callback_time;
    auto t0 = std::chrono::steady_clock::now();
    {
      FillWritebackScope writeback(fill_registry_, m->target_name(),
          is_insert ? FillWritebackKind::Insert : FillWritebackKind::Delete);
      if (is_insert) {
        m->OnEdgesBatchInserted(*this, changes);
      } else {
        m->OnEdgesBatchDeleted(*this, changes);
      }
    }
    fill_registry_->RecordMaintenanceTime(
        m->target_name(), is_insert,
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - t0)
            .count());
  }
}

Status UpdateTransaction::BatchAddVertices(
    label_t label, std::shared_ptr<IRecordBatchSupplier> supplier) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  const auto primary = graph_.schema().get_vertex_primary_key(label).at(0);
  const auto properties = graph_.schema().get_vertex_properties(label);
  const auto names = graph_.schema().get_vertex_property_names(label);
  const size_t keyPosition = std::get<2>(primary);
  std::vector<vid_t> existing;
  graph_.GetVertexSet(label, timestamp_).foreach_vertex([&](vid_t vertex) {
    existing.push_back(vertex);
  });
  size_t cursor = 0;
  while (auto batch = supplier->GetNextBatch()) {
    if (batch->num_columns() != static_cast<int>(properties.size() + 1)) {
      std::vector<DataType> types;
      std::vector<int> positions;
      for (const auto& field : batch->schema()->fields()) {
        auto it = std::find(names.begin(), names.end(), field->name());
        if (it == names.end())
          THROW_INVALID_ARGUMENT_EXCEPTION(
              "Partial batch contains a primary key or unknown property");
        positions.push_back(it - names.begin());
        types.push_back(properties[positions.back()]);
      }
      auto columns = detail::cast_batch_columns(batch, types);
      for (int64_t row = 0; row < batch->num_rows(); ++row) {
        if (cursor >= existing.size())
          THROW_INVALID_ARGUMENT_EXCEPTION(
              "Backfill exceeds the target vertex set");
        for (size_t col = 0; col < columns.size(); ++col)
          if (!UpdateVertexProperty(
                  label, existing[cursor], positions[col],
                  detail::batch_property(columns[col], row, types[col].id())))
            return Status(StatusCode::ERR_INVALID_ARGUMENT,
                          "Transactional backfill failed");
        ++cursor;
      }
      continue;
    }
    auto types = properties;
    types.insert(types.begin() + keyPosition, std::get<0>(primary));
    auto columns = detail::cast_batch_columns(batch, types);
    for (int64_t row = 0; row < batch->num_rows(); ++row) {
      std::vector<Property> values;
      for (size_t col = 0; col < columns.size(); ++col)
        if (col != keyPosition)
          values.push_back(
              detail::batch_property(columns[col], row, types[col].id()));
      vid_t vertex;
      if (!AddVertex(label,
                     detail::batch_property(columns[keyPosition], row,
                                            types[keyPosition].id()),
                     values, vertex))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Transactional vertex batch insertion failed");
    }
  }
  return Status::OK();
}

Status UpdateTransaction::BatchAddEdges(
    label_t source, label_t destination, label_t edge,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  const auto srcType =
      std::get<0>(graph_.schema().get_vertex_primary_key(source).at(0));
  const auto dstType =
      std::get<0>(graph_.schema().get_vertex_primary_key(destination).at(0));
  std::vector<DataType> types{srcType, dstType};
  const auto properties =
      graph_.schema().get_edge_properties(source, destination, edge);
  types.insert(types.end(), properties.begin(), properties.end());
  while (auto batch = supplier->GetNextBatch()) {
    auto columns = detail::cast_batch_columns(batch, types);
    for (int64_t row = 0; row < batch->num_rows(); ++row) {
      vid_t src, dst;
      if (!graph_.get_lid(source,
                          detail::batch_property(columns[0], row, srcType.id()),
                          src, timestamp_) ||
          !graph_.get_lid(destination,
                          detail::batch_property(columns[1], row, dstType.id()),
                          dst, timestamp_))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Batch endpoint does not exist");
      std::vector<Property> values;
      for (size_t col = 2; col < columns.size(); ++col)
        values.push_back(
            detail::batch_property(columns[col], row, types[col].id()));
      if (!AddEdge(source, src, destination, dst, edge, values))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Transactional edge batch insertion failed");
    }
  }
  return Status::OK();
}

Status UpdateTransaction::BatchUpdateVertexProperties(
    label_t label, const std::vector<std::string>& names,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  auto keyType =
      std::get<0>(graph_.schema().get_vertex_primary_key(label).at(0));
  std::vector<DataType> types{keyType};
  std::vector<int> positions;
  auto schema = graph_.schema().get_vertex_schema(label);
  for (const auto& name : names) {
    positions.push_back(schema->get_property_index(name));
    if (positions.back() < 0)
      THROW_INVALID_ARGUMENT_EXCEPTION("Unknown vertex property: " + name);
    types.push_back(
        graph_.schema().get_vertex_properties(label).at(positions.back()));
  }
  while (auto batch = supplier->GetNextBatch()) {
    auto columns = detail::cast_batch_columns(batch, types);
    for (int64_t row = 0; row < batch->num_rows(); ++row) {
      vid_t vertex;
      if (!graph_.get_lid(label,
                          detail::batch_property(columns[0], row, keyType.id()),
                          vertex, timestamp_))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Batch vertex does not exist");
      for (size_t col = 1; col < columns.size(); ++col)
        if (!UpdateVertexProperty(
                label, vertex, positions[col - 1],
                detail::batch_property(columns[col], row, types[col].id())))
          return Status(StatusCode::ERR_INVALID_ARGUMENT,
                        "Transactional property batch failed");
    }
  }
  return Status::OK();
}

Status UpdateTransaction::SetEdgeProperties(
    label_t source, label_t destination, label_t edge,
    std::vector<std::string> names,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  const auto srcType =
      std::get<0>(graph_.schema().get_vertex_primary_key(source).at(0));
  const auto dstType =
      std::get<0>(graph_.schema().get_vertex_primary_key(destination).at(0));
  auto schema = graph_.schema().get_edge_schema(source, destination, edge);
  std::vector<DataType> types{srcType, dstType};
  std::vector<int> positions;
  for (const auto& name : names) {
    positions.push_back(schema->get_property_index(name));
    if (positions.back() < 0)
      THROW_INVALID_ARGUMENT_EXCEPTION("Unknown edge property: " + name);
    types.push_back(graph_.schema()
                        .get_edge_properties(source, destination, edge)
                        .at(positions.back()));
  }
  std::set<std::pair<vid_t, vid_t>> seen;
  while (auto batch = supplier->GetNextBatch()) {
    auto columns = detail::cast_batch_columns(batch, types);
    for (int64_t row = 0; row < batch->num_rows(); ++row) {
      vid_t src, dst;
      if (!graph_.get_lid(source,
                          detail::batch_property(columns[0], row, srcType.id()),
                          src, timestamp_) ||
          !graph_.get_lid(destination,
                          detail::batch_property(columns[1], row, dstType.id()),
                          dst, timestamp_))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Batch endpoint does not exist");
      if (!seen.emplace(src, dst).second)
        THROW_RUNTIME_ERROR(
            "REL FILL requires one source row per endpoint key");
      auto edges =
          GetGenericOutgoingGraphView(source, destination, edge).get_edges(src);
      std::vector<std::pair<int32_t, int32_t>> offsets;
      for (auto it = edges.begin(); it != edges.end(); ++it)
        if (it.get_vertex() == dst)
          offsets.emplace_back(
              it.get_offset(),
              ResolveIncomingOffset(graph_, timestamp_, source, destination,
                                    edge, src, dst, it.get_offset()));
      for (const auto& [out, in] : offsets)
        for (size_t col = 2; col < columns.size(); ++col)
          if (!UpdateEdgeProperty(
                  source, src, destination, dst, edge, out, in,
                  positions[col - 2],
                  detail::batch_property(columns[col], row, types[col].id())))
            return Status(StatusCode::ERR_INVALID_ARGUMENT,
                          "Transactional edge property batch failed");
    }
  }
  return Status::OK();
}

Status UpdateTransaction::BatchUpdateEdgePropertiesConstant(
    label_t source, label_t destination, label_t edge,
    const std::vector<std::string>& names,
    const std::vector<Property>& values) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  if (names.size() != values.size())
    return Status(StatusCode::ERR_INVALID_ARGUMENT,
                  "Property/value size mismatch");
  std::vector<int> positions;
  auto schema = graph_.schema().get_edge_schema(source, destination, edge);
  for (size_t i = 0; i < names.size(); ++i) {
    positions.push_back(schema->get_property_index(names[i]));
    if (positions.back() < 0 ||
        graph_.schema()
                .get_edge_properties_id(source, destination, edge)
                .at(positions.back()) != values[i].type())
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Invalid constant edge property update");
  }
  std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>> edges;
  auto view = GetGenericOutgoingGraphView(source, destination, edge);
  graph_.GetVertexSet(source, timestamp_).foreach_vertex([&](vid_t src) {
    for (auto it = view.get_edges(src).begin(); it != view.get_edges(src).end();
         ++it) {
      auto dst = it.get_vertex();
      edges.emplace_back(
          src, dst, it.get_offset(),
          ResolveIncomingOffset(graph_, timestamp_, source, destination, edge,
                                src, dst, it.get_offset()));
    }
  });
  for (const auto& [src, dst, out, in] : edges)
    for (size_t col = 0; col < positions.size(); ++col)
      if (!UpdateEdgeProperty(source, src, destination, dst, edge, out, in,
                              positions[col], values[col]))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Constant edge update failed");
  return Status::OK();
}

Status UpdateTransaction::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::pair<vid_t, vid_t>>& edges) {
  if (fill_registry_) {
    fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);
  }
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  if (edges.empty())
    return Status::OK();

  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);

  // Phase 1: Add all edges to the graph (with WAL + undo, no maintainer
  // notification).
  EdgeChangeBatch successful;
  successful.reserve(edges.size());

  // Bundled CSR storage grows each adjacency list as needed.  Non-bundled
  // edge-property rows need one capacity reservation for the whole batch.
  const auto& edge_table =
      graph_.get_edge_table(src_label, dst_label, edge_label);
  const bool is_bundled = graph_.schema()
                              .get_edge_properties(src_label, dst_label,
                                                   edge_label)
                              .empty() ||
      edge_table.get_edge_data_accessor(0).is_bundled();
  if (!is_bundled) {
    const auto size = edge_table.Size();
    if (size + edges.size() > edge_table.Capacity()) {
      const auto required = size + edges.size();
      auto new_capacity = required < 4096
                              ? 4096
                              : required + required / 4;
      auto status =
          graph_.EnsureCapacity(src_label, dst_label, edge_label, new_capacity);
      if (!status.ok()) {
        LOG(ERROR) << "BatchAddEdges: Failed to ensure capacity: "
                   << status.ToString();
        return status;
      }
    }
  }

  for (auto& [src_lid, dst_lid] : edges) {
    InsertEdgeRedo::Serialize(arc_, src_label, GetVertexId(src_label, src_lid),
                              dst_label, GetVertexId(dst_label, dst_lid),
                              edge_label, {});
    op_num_ += 1;

    auto [oe_offset, ie_offset] = InsertEdgeWithUndo(
        src_label, src_lid, dst_label, dst_lid, edge_label, {});

    successful.push_back(MakeEdgeChange(
        graph_, timestamp_, EdgeChangeKind::INSERT, edge_label, src_label,
        dst_label, src_lid, dst_lid, oe_offset, ie_offset,
        successful.size()));
  }

  // Phase 2: Batch notify maintainers once for all edges.
  if (!successful.empty()) {
    NotifyFillMaintainersBatch(successful);
  }

  return Status::OK();
}

Status UpdateTransaction::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>& edges) {
  if (fill_registry_) {
    fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);
  }
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  if (edges.empty())
    return Status::OK();

  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);

  const bool notify = fill_registry_ &&
      !fill_registry_->GetMaintainers(edge_label, src_label, dst_label).empty();
  EdgeChangeBatch changes;
  if (notify) changes.reserve(edges.size());

  // Capacity check once per batch, and only for non-bundled (row) tables:
  // for bundled tables the CSR grows per vertex on demand and Size() is an
  // O(total-edges) scan, so calling it per edge would be quadratic.
  const auto& edge_table = graph_.get_edge_table(src_label, dst_label, edge_label);
  const bool is_bundled = graph_.schema()
                             .get_edge_properties(src_label, dst_label, edge_label)
                             .empty() || edge_table.get_edge_data_accessor(0).is_bundled();
  if (!is_bundled) {
    const auto size = edge_table.Size();
    if (size + edges.size() > edge_table.Capacity()) {
      auto new_capacity = size + edges.size() < 4096
                              ? 4096
                              : size + edges.size() + (size + edges.size()) / 4;
      auto status =
          graph_.EnsureCapacity(src_label, dst_label, edge_label, new_capacity);
      if (!status.ok()) {
        LOG(ERROR) << "BatchAddEdges: EnsureCapacity failed: "
                   << status.ToString();
        return status;
      }
    }
  }

  for (auto& [src_lid, dst_lid, props] : edges) {
    InsertEdgeRedo::Serialize(arc_, src_label, GetVertexId(src_label, src_lid),
                              dst_label, GetVertexId(dst_label, dst_lid),
                              edge_label, props);
    op_num_ += 1;

    auto [oe_offset, ie_offset] = InsertEdgeWithUndo(
        src_label, src_lid, dst_label, dst_lid, edge_label, props);

    if (notify) changes.push_back(MakeEdgeChange(
        graph_, timestamp_, EdgeChangeKind::INSERT, edge_label, src_label,
        dst_label, src_lid, dst_lid, oe_offset, ie_offset, changes.size(),
        props));
  }

  if (!changes.empty()) {
    NotifyFillMaintainersBatch(changes);
  }

  return Status::OK();
}

Status UpdateTransaction::BatchDeleteEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t>>& edges) {
  return BatchDeleteEdges(src_label, dst_label, edge_label, edges, false);
}

Status UpdateTransaction::BatchDeleteEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t>>& edges, bool all_parallel,
    bool unique_endpoint_pairs) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  if (fill_registry_) {
    fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);
  }
  if (edges.empty())
    return Status::OK();

  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);

  // Phase 1: Locate every edge and record its CSR offsets WITHOUT deleting
  // anything, so the batch notification below still sees the pre-delete graph
  // state (same ordering as the single-edge path, where
  // NotifyFillMaintainers runs ahead of graph_.DeleteEdge).
  struct PendingEdge {
    vid_t src_lid;
    vid_t dst_lid;
    int32_t oe_offset;
    int32_t ie_offset;
    size_t property_row;
    timestamp_t edge_timestamp;
  };
  std::vector<PendingEdge> pending;
  pending.reserve(edges.size());
  // Physical offsets are unique within a source adjacency list. A packed
  // key preserves that identity without a tree allocation for every edge in
  // a large derived-relation batch.
  phmap::flat_hash_set<uint64_t> selected;
  selected.reserve(edges.size());
  const auto property_count = graph_.schema()
      .get_edge_schema(src_label, dst_label, edge_label)->properties.size();
  const bool batch_resolve_incoming = edges.size() >= 1024 &&
      property_count != 0 &&
      !graph_.GetEdgeDataAccessor(src_label, dst_label, edge_label, 0)
           .is_bundled();
  const bool batch_resolve_empty = edges.size() >= 1024 &&
      property_count == 0;

  const auto outgoing =
      GetGenericOutgoingGraphView(src_label, dst_label, edge_label);
  for (auto& [src_lid, dst_lid] : edges) {
    if (!graph_.IsValidLid(src_label, src_lid, timestamp_) ||
        !graph_.IsValidLid(dst_label, dst_lid, timestamp_)) {
      THROW_RUNTIME_ERROR(
          "Source or destination vertex id is out of range or "
          "already deleted");
    }

    auto oe_edges = outgoing.get_edges(src_lid);
    bool found = false;

    for (auto it = oe_edges.begin(); it != oe_edges.end(); ++it) {
      if (it.get_vertex() != dst_lid)
        continue;
      const uint64_t physical_key =
          (uint64_t(src_lid) << 32) | uint32_t(it.get_offset());
      if (selected.emplace(physical_key).second) {
        const auto oe_offset = it.get_offset();
        const auto ie_offset = (batch_resolve_incoming || batch_resolve_empty) ? -1 :
            ResolveIncomingOffset(graph_, timestamp_, src_label, dst_label,
                                  edge_label, src_lid, dst_lid, oe_offset);
        const size_t property_row = batch_resolve_incoming
            ? *static_cast<const size_t*>(it.get_data_ptr()) : 0;
        pending.push_back({src_lid, dst_lid, oe_offset, ie_offset,
                           property_row, it.get_timestamp()});
        found = true;
        if (!all_parallel)
          break;
      }
    }
    if (!found) {
      LOG(WARNING) << "BatchDeleteEdges: edge not found: src=" << src_lid
                   << " dst=" << dst_lid;
    }
  }

  if (batch_resolve_incoming && !pending.empty()) {
    // The two directions of an unbundled CSR edge share one property-row ID.
    // Match all selected outgoing rows with one incoming scan per destination
    // instead of repeatedly scanning the same high-degree destination list.
    // Parallel edges have distinct row IDs, so their offsets remain exact.
    std::unordered_map<size_t, size_t> wanted_rows;
    wanted_rows.reserve(pending.size());
    std::unordered_set<vid_t> destinations;
    destinations.reserve(pending.size());
    bool use_batch = true;
    for (size_t i = 0; i < pending.size(); ++i) {
      if (!wanted_rows.emplace(pending[i].property_row, i).second) {
        use_batch = false;
        break;
      }
      destinations.insert(pending[i].dst_lid);
    }
    if (use_batch) {
      const auto incoming = GetGenericIncomingGraphView(
          dst_label, src_label, edge_label);
      for (vid_t dst_lid : destinations) {
        const auto adjacent = incoming.get_edges(dst_lid);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
          const auto row = *static_cast<const size_t*>(it.get_data_ptr());
          const auto found = wanted_rows.find(row);
          if (found == wanted_rows.end())
            continue;
          auto& edge = pending[found->second];
          if (edge.dst_lid != dst_lid || edge.src_lid != it.get_vertex() ||
              edge.ie_offset >= 0) {
            use_batch = false;
            break;
          }
          edge.ie_offset = it.get_offset();
        }
        if (!use_batch)
          break;
      }
    }
    // Retain the existing physical identity resolver for unusual storage
    // layouts or an incomplete scan, rather than weakening delete validation.
    if (!use_batch || std::any_of(pending.begin(), pending.end(),
                                 [](const auto& edge) {
                                   return edge.ie_offset < 0;
                                 })) {
      for (auto& edge : pending)
        edge.ie_offset = ResolveIncomingOffset(
            graph_, timestamp_, src_label, dst_label, edge_label,
            edge.src_lid, edge.dst_lid, edge.oe_offset);
    }
  }

  if (batch_resolve_empty && !pending.empty()) {
    // An empty-property edge's physical identity is its rank among edges
    // with the same endpoints and timestamp.  Phase 1 selects the first
    // available outgoing edge for every requested pair, so the selected
    // edges form a prefix of each such rank group.  Scan each destination's
    // incoming CSR once and assign the same prefix of incoming offsets.
    // The timestamp key preserves visibility when old and newly added
    // parallel edges coexist.
    std::map<vid_t, std::vector<size_t>> by_destination;
    for (size_t i = 0; i < pending.size(); ++i)
      by_destination[pending[i].dst_lid].push_back(i);
    const auto incoming = GetGenericIncomingGraphView(
        dst_label, src_label, edge_label);
    for (const auto& [destination, positions] : by_destination) {
      using RankKey = std::pair<vid_t, timestamp_t>;
      std::map<RankKey, std::vector<size_t>> wanted;
      for (const auto position : positions) {
        const auto& edge = pending[position];
        wanted[{edge.src_lid, edge.edge_timestamp}].push_back(position);
      }
      std::map<RankKey, size_t> assigned;
      const auto adjacent = incoming.get_edges(destination);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        const RankKey key{it.get_vertex(), it.get_timestamp()};
        const auto found = wanted.find(key);
        if (found == wanted.end()) continue;
        auto& next = assigned[key];
        if (next < found->second.size())
          pending[found->second[next++]].ie_offset = it.get_offset();
      }
    }
    if (std::any_of(pending.begin(), pending.end(), [](const auto& edge) {
          return edge.ie_offset < 0;
        })) {
      for (auto& edge : pending)
        edge.ie_offset = ResolveIncomingOffset(
            graph_, timestamp_, src_label, dst_label, edge_label,
            edge.src_lid, edge.dst_lid, edge.oe_offset);
    }
  }

  // Phase 2: Batch notify maintainers BEFORE deletion so pattern matching
  // sees all batch edges still present (mirrors the embedded path in
  // StorageAPUpdateInterface::BatchDeleteEdges).
  EdgeChangeBatch changes;
  changes.reserve(pending.size());
  for (const auto& edge : pending) {
    changes.push_back(MakeEdgeChange(
        graph_, timestamp_, EdgeChangeKind::DELETE, edge_label, src_label,
        dst_label, edge.src_lid, edge.dst_lid, edge.oe_offset, edge.ie_offset,
        changes.size()));
  }
  if (!changes.empty()) {
    NotifyFillMaintainersBatch(changes);
  }

  // Phase 3: Delete all located edges (WAL redo + undo log per edge).
  // Offsets recorded in Phase 1 stay valid: nothing structurally modifies
  // the (src_label, dst_label, edge_label) CSR lists in between.
  std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>> located;
  located.reserve(pending.size());
  for (const auto& pe : pending)
    located.emplace_back(pe.src_lid, pe.dst_lid, pe.oe_offset, pe.ie_offset);
  auto occurrences = unique_endpoint_pairs && !all_parallel
      ? std::vector<std::optional<EdgeOccurrenceRedo>>(located.size())
      : BatchEdgeOccurrenceRedo(graph_, timestamp_, src_label, dst_label, edge_label, located);
  if (unique_endpoint_pairs && !all_parallel)
    for (size_t index = 0; index < pending.size(); ++index)
      occurrences[index] = EdgeOccurrenceRedo{
          src_label, graph_.GetOid(src_label, pending[index].src_lid, timestamp_),
          dst_label, graph_.GetOid(dst_label, pending[index].dst_lid, timestamp_),
          edge_label, 0, 0};
  for (size_t index = 0; index < pending.size(); ++index) {
    auto& pe = pending[index];
    RemoveEdgeByOccurrenceRedo::Serialize(
        arc_, occurrences[index] ? *occurrences[index] :
        MakeEdgeOccurrenceRedo(graph_, timestamp_, src_label, dst_label,
            edge_label, pe.src_lid, pe.dst_lid, pe.oe_offset, pe.ie_offset));
    op_num_ += 1;
    const auto timestamps = EdgeTimestampPreimage(graph_, timestamp_, src_label,
        dst_label, edge_label, pe.src_lid, pe.dst_lid, pe.oe_offset, pe.ie_offset);
    auto status =
        graph_.DeleteEdge(src_label, pe.src_lid, dst_label, pe.dst_lid,
                          edge_label, pe.oe_offset, pe.ie_offset, timestamp_);
    if (!status.ok()) {
      LOG(ERROR) << "BatchDeleteEdges: Failed to delete edge: "
                 << status.ToString();
      return status;
    }
    undo_logs_.push(std::make_unique<RemoveEdgeUndo>(
        src_label, dst_label, edge_label, pe.src_lid, pe.dst_lid, pe.oe_offset,
        pe.ie_offset, timestamps.first, timestamps.second));
  }

  return Status::OK();
}

Status UpdateTransaction::BatchApplyEdgeUpdates(
    const std::vector<EdgeUpdateGroup>& groups) {
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  for (const auto& group : groups) {
    if (group.deletions.empty()) continue;
    auto status = BatchDeleteEdges(group.srcLabel, group.dstLabel,
                                   group.edgeLabel, group.deletions);
    if (!status.ok()) return status;
  }
  for (const auto& group : groups) {
    if (group.insertions.empty()) continue;
    auto status = BatchAddEdges(group.srcLabel, group.dstLabel,
                                group.edgeLabel, group.insertions);
    if (!status.ok()) return status;
  }
  return Status::OK();
}

Status StorageTPUpdateInterface::BatchApplyEdgeUpdates(
    const std::vector<EdgeUpdateGroup>& groups) {
  return txn_.BatchApplyEdgeUpdates(groups);
}

Property UpdateTransaction::GetVertexProperty(label_t label, vid_t lid,
                                              int col_id) const {
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  auto prop_name =
      graph_.schema().get_vertex_schema(label)->get_property_name(col_id);
  ENSURE_VERTEX_PROPERTY_NOT_DELETED(label, prop_name);
  auto col = graph_.GetVertexPropertyColumn(label, col_id);
  if (!graph_.IsValidLid(label, lid, timestamp_)) {
    THROW_INVALID_ARGUMENT_EXCEPTION(
        "Vertex lid is not valid in this transaction");
  }
  if (col == nullptr) {
    THROW_INVALID_ARGUMENT_EXCEPTION("Fail to find property column");
  }
  return col->get_prop(lid);
}

Property UpdateTransaction::GetVertexId(label_t label, vid_t lid) const {
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  return graph_.GetOid(label, lid, timestamp_);
}

bool UpdateTransaction::GetVertexIndex(label_t label, const Property& id,
                                       vid_t& index) const {
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  return graph_.get_lid(label, id, index, timestamp_);
}

Property UpdateTransaction::OwnPropertyPreimage(Property value) {
  if (value.type() == DataTypeId::kVarchar) {
    property_preimages_.emplace_back(value.as_string_view());
    value.set_string_view(property_preimages_.back());
  }
  return value;
}

bool UpdateTransaction::UpdateVertexProperty(label_t label, vid_t lid,
                                             int col_id,
                                             const Property& value) {
  if (fill_registry_) fill_registry_->AssertStagedVertexMutationAllowed(label, col_id);
  // Property subscriptions mark exactly the dependent source queries dirty.
  // Unrelated per-row SETs must not recompute every index on every row.
  // Commit still performs the complete freshness barrier.
  RefreshSourceAfterMutation refresh{*this, fill_registry_, false};

  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  auto prop_name =
      graph_.schema().get_vertex_schema(label)->get_property_name(col_id);
  ENSURE_VERTEX_PROPERTY_NOT_DELETED(label, prop_name);
  if (!graph_.IsValidLid(label, lid, timestamp_)) {
    LOG(ERROR) << "Vertex lid " << lid << " of label "
               << graph_.schema().get_vertex_label_name(label)
               << " is not valid in this transaction.";
    return false;
  }
  const auto& types = graph_.schema().get_vertex_schema(label)->property_types;
  if (static_cast<size_t>(col_id) >= types.size()) {
    return false;
  }
  if (types[col_id].id() != value.type()) {
    return false;
  }
  // The label, property and visibility checks above already cover this read.
  // Retain the pre-image once for both the no-op check and transaction undo.
  const auto column = graph_.GetVertexPropertyColumn(label, col_id);
  if (column == nullptr)
    THROW_INVALID_ARGUMENT_EXCEPTION("Fail to find property column");
  const auto previous = column->get_prop(lid);
  if (previous == value)
    return true;
  UpdateVertexPropRedo::Serialize(arc_, label, GetVertexId(label, lid), col_id,
                                  value);

  auto old_prop = OwnPropertyPreimage(previous);
  auto status =
      graph_.UpdateVertexProperty(label, lid, col_id, value, timestamp_);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to update vertex property: " << status.ToString();
    return false;
  }
  undo_logs_.push(
      std::make_unique<UpdateVertexPropUndo>(label, lid, col_id, old_prop));
  op_num_ += 1;

  // Notify FILL maintainers watching this vertex property (Issue 8).
  if (fill_registry_) {
    auto maintainers = fill_registry_->GetVertexPropMaintainers(label, col_id);
    for (auto& m : maintainers) {
      FillMaintenanceProfiler::Callback callback_time;
      m->OnVertexPropertyChanged(*this, label, lid, col_id, old_prop, value);
    }
  }
  return true;
}

bool UpdateTransaction::UpdateVertexPropertyBatch(
    label_t label, int col_id,
    const std::vector<std::pair<vid_t, Property>>& updates,
    size_t num_threads) {
  if (fill_registry_) fill_registry_->AssertStagedVertexMutationAllowed(label, col_id);

  if (updates.empty()) {
    return true;
  }
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  auto prop_name =
      graph_.schema().get_vertex_schema(label)->get_property_name(col_id);
  ENSURE_VERTEX_PROPERTY_NOT_DELETED(label, prop_name);
  const auto types = graph_.schema().get_vertex_properties(label);
  if (static_cast<size_t>(col_id) >= types.size()) {
    return false;
  }
  const auto expected_type = types[col_id].id();
  const bool hasSubscribers = fill_registry_ &&
      !fill_registry_->GetVertexPropMaintainers(label, col_id).empty();
  if (hasSubscribers) {
    for (const auto& [lid, value] : updates)
      if (!UpdateVertexProperty(label, lid, col_id, value))
        return false;
    return true;
  }

  // The schema checks above apply to the whole batch. Keep the column alive
  // once instead of acquiring/releasing its shared_ptr for every read and
  // write on every worker. Per-row visibility and type checks stay below;
  // scalar column writes follow the same path as VertexTable::UpdateProperty.
  const auto property_column = graph_.GetVertexPropertyColumn(label, col_id);
  if (property_column == nullptr) {
    return false;
  }
  auto* const column = property_column.get();

  // String pre-images must own their bytes before the column is overwritten.
  // Keep these writes serial, including repeated VIDs, but share the schema
  // checks, column handle and transaction undo/redo record across the batch.
  if (expected_type == DataTypeId::kVarchar) {
    std::vector<std::pair<vid_t, Property>> oldValues;
    std::vector<std::pair<Property, Property>> oidValues;
    oldValues.reserve(updates.size());
    oidValues.reserve(updates.size());
    std::string error;
    try {
      for (const auto& [lid, value] : updates) {
        if (!graph_.IsValidLid(label, lid, timestamp_) ||
            value.type() != expected_type) {
          error = "Invalid vertex or property type in string batch update";
          break;
        }
        const auto previous = column->get_prop(lid);
        if (previous == value)
          continue;
        const auto old = OwnPropertyPreimage(previous);
        const auto next = OwnPropertyPreimage(value);
        const auto oid = GetVertexId(label, lid);
        oldValues.emplace_back(lid, old);
        oidValues.emplace_back(oid, next);
        MeasureFillPhysicalWrite([&] {
          column->set_any(lid, next, /*insert_safe=*/true);
        });
      }
    } catch (const std::exception& e) {
      error = e.what();
    }
    const auto applied = oldValues.size();
    if (applied) {
      undo_logs_.push(std::make_unique<UpdateVertexPropBatchUndo>(
          label, col_id, std::move(oldValues)));
      op_num_ += applied;
      UpdateVertexPropBatchRedo::Serialize(arc_, label, col_id, oidValues);
    }
    if (!error.empty()) {
      LOG(ERROR) << "Failed to update vertex property: " << error;
      return false;
    }
    return true;
  }

  // Every element is validated inside its slice, immediately before its
  // write, so no bad batch can leave the column partially updated while the
  // validation cost stays inside the parallel region (a serial pre-pass over
  // millions of elements dominated the measured writeback time at 10%).
  // Slice count: keep each slice large enough to amortize thread setup.
  constexpr size_t kMinUpdatesPerThread = 4096;
  const bool profileBatch =
      neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
  const auto batchStarted = profileBatch ? std::chrono::steady_clock::now()
                                        : std::chrono::steady_clock::time_point{};
  const size_t actual_threads = std::min<size_t>(
      num_threads, (updates.size() + kMinUpdatesPerThread - 1) /
                       kMinUpdatesPerThread);
  const size_t threadCount = std::max<size_t>(1, actual_threads);

  // Per-thread slice work: read the pre-image, apply the physical column
  // write and stage the redo record bytes in a thread-local archive. All
  // transactional bookkeeping (arc_, undo_logs_, op_num_, maintainer
  // notification) stays on the calling thread.
  struct SliceResult {
    InArchive redoArc;
    std::vector<std::pair<Property, Property>> oidValues;  // (oid, value)
    std::vector<std::pair<vid_t, Property>> oldValues;     // (lid, pre-image)
    std::string error;
  };
  std::vector<SliceResult> slices(threadCount);
  auto runSlice = [&](size_t w) {
    const size_t begin = updates.size() * w / threadCount;
    const size_t end = updates.size() * (w + 1) / threadCount;
    auto& slice = slices[w];
    slice.oidValues.reserve(end - begin);
    slice.oldValues.reserve(end - begin);
    for (size_t i = begin; i < end; ++i) {
      const auto& [lid, value] = updates[i];
      // Validation happens per element inside the slice so the parallel
      // region absorbs it. On failure the slice's already-applied writes
      // are still covered: the merge phase below pushes their pre-images
      // as a partial undo entry before returning false.
      if (!graph_.IsValidLid(label, lid, timestamp_)) {
        slice.error = "Vertex lid " + std::to_string(lid) +
                      " of label " +
                      graph_.schema().get_vertex_label_name(label) +
                      " is not valid in this transaction.";
        return;
      }
      if (expected_type != value.type()) {
        slice.error = "Vertex property type mismatch in batch update.";
        return;
      }
      const auto old_prop = column->get_prop(lid);
      column->set_any(lid, value);
      slice.oldValues.emplace_back(lid, old_prop);
      slice.oidValues.emplace_back(GetVertexId(label, lid), value);
    }
    // One batch record per slice: replay applies the elements in order.
    UpdateVertexPropBatchRedo::Serialize(slice.redoArc, label, col_id,
                                         slice.oidValues);
  };
  auto runSliceSafe = [&](size_t w) {
    try {
      runSlice(w);
    } catch (const std::exception& e) {
      slices[w].error = e.what();
    }
  };
  // Worker threads cannot see the caller's thread-local maintainer scope.
  // Measure this storage batch once on the calling thread. The span includes
  // row validation and old-value reads, so it is an upper bound on physical
  // column writes, never a sum of overlapping worker times.
  const bool measureWriteback = FillWritebackScope::Active();
  const auto writebackStarted = measureWriteback
      ? std::chrono::steady_clock::now()
      : std::chrono::steady_clock::time_point{};
  if (threadCount > 1) {
    std::vector<std::thread> workers;
    workers.reserve(threadCount - 1);
    for (size_t w = 1; w < threadCount; ++w) {
      workers.emplace_back(runSliceSafe, w);
    }
    runSliceSafe(0);
    for (auto& worker : workers) {
      worker.join();
    }
  } else {
    runSliceSafe(0);
  }
  if (measureWriteback) {
    bool wrote = false;
    for (const auto& slice : slices) wrote |= !slice.oldValues.empty();
    if (wrote) {
      FillWritebackScope::RecordPhysicalWrite(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - writebackStarted).count());
    }
  }

  // Append every slice's redo bytes verbatim; each slice is one complete
  // kUpdateVertexPropBatch record.
  const auto appendStarted = profileBatch ? std::chrono::steady_clock::now()
                                         : std::chrono::steady_clock::time_point{};
  const auto redoBefore = arc_.GetSize();
  const auto redoAddress = reinterpret_cast<uintptr_t>(arc_.GetBuffer());
  size_t appliedCount = 0;
  std::string error;
  std::vector<std::pair<vid_t, Property>> mergedOlds;
  for (auto& slice : slices) {
    if (!slice.error.empty() && error.empty())
      error = slice.error;
    if (slice.redoArc.GetSize() != 0)
      arc_.AddBytes(slice.redoArc.GetBuffer(), slice.redoArc.GetSize());
    appliedCount += slice.oldValues.size();
    mergedOlds.insert(mergedOlds.end(),
                     std::make_move_iterator(slice.oldValues.begin()),
                     std::make_move_iterator(slice.oldValues.end()));
  }
  if (!mergedOlds.empty())
    undo_logs_.push(std::make_unique<UpdateVertexPropBatchUndo>(
        label, col_id, std::move(mergedOlds)));
  op_num_ += appliedCount;
  if (profileBatch) {
    LOG(INFO) << "VertexPropertyBatchProfile rows=" << updates.size()
              << " workers=" << threadCount << " redo_before=" << redoBefore
              << " redo_added=" << arc_.GetSize() - redoBefore
              << " redo_reallocated="
              << (redoAddress != reinterpret_cast<uintptr_t>(arc_.GetBuffer()))
              << " workers_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     appendStarted - batchStarted).count()
              << " append_ns="
              << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     std::chrono::steady_clock::now() - appendStarted).count();
  }
  if (!error.empty()) {
    LOG(ERROR) << "Failed to update vertex property: " << error;
    return false;
  }
  return true;
}

bool UpdateTransaction::UpdateEdgeProperty(label_t src_label, vid_t src,
                                           label_t dst_label, vid_t dst,
                                           label_t edge_label, int32_t col_id,
                                           const Property& value) {
  if (fill_registry_) fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label, col_id);

  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);
  auto index =
      graph_.schema().generate_edge_label(src_label, dst_label, edge_label);
  auto prop_name = graph_.schema()
                       .get_edge_schema(src_label, dst_label, edge_label)
                       ->get_property_name(col_id);
  ENSURE_EDGE_PROPERTY_NOT_DELETED(index, prop_name);
  if (!graph_.IsValidLid(src_label, src, timestamp_) ||
      !graph_.IsValidLid(dst_label, dst, timestamp_)) {
    THROW_RUNTIME_ERROR(
        "Source or destination vertex id is out of range or "
        "already deleted");
  }
  auto outgoing = GetGenericOutgoingGraphView(src_label, dst_label, edge_label);
  std::vector<std::pair<int32_t, int32_t>> offsets;
  auto edges = outgoing.get_edges(src);
  for (auto it = edges.begin(); it != edges.end(); ++it)
    if (it.get_vertex() == dst)
      offsets.emplace_back(it.get_offset(), ResolveIncomingOffset(graph_, timestamp_,
          src_label, dst_label, edge_label, src, dst, it.get_offset()));
  for (const auto& [oeOffset, ieOffset] : offsets)
    if (!UpdateEdgeProperty(src_label, src, dst_label, dst, edge_label,
                            oeOffset, ieOffset, col_id, value))
      return false;

  return true;
}

bool UpdateTransaction::UpdateEdgeProperty(label_t src_label, vid_t src,
                                           label_t dst_label, vid_t dst,
                                           label_t edge_label,
                                           int32_t oe_offset, int32_t ie_offset,
                                           int32_t col_id,
                                           const Property& value) {
  if (fill_registry_) fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label, col_id);

  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);
  auto index =
      graph_.schema().generate_edge_label(src_label, dst_label, edge_label);
  auto prop_name = graph_.schema()
                       .get_edge_schema(src_label, dst_label, edge_label)
                       ->get_property_name(col_id);
  ENSURE_EDGE_PROPERTY_NOT_DELETED(index, prop_name);
  if (!graph_.IsValidLid(src_label, src, timestamp_) ||
      !graph_.IsValidLid(dst_label, dst, timestamp_)) {
    THROW_RUNTIME_ERROR(
        "Source or destination vertex id is out of range or "
        "already deleted");
  }
  const auto types = graph_.schema().get_edge_properties(src_label, dst_label, edge_label);
  if (col_id < 0 || static_cast<size_t>(col_id) >= types.size() ||
      types[col_id].id() != value.type())
    return false;
  auto accessor = graph_.GetEdgeDataAccessor(src_label, dst_label, edge_label, col_id);
  auto outgoing = GetGenericOutgoingGraphView(src_label, dst_label, edge_label);
  auto edges = outgoing.get_edges(src);
  Property old_prop;
  bool found = false;
  for (auto it = edges.begin(); it != edges.end(); ++it) {
    if (it.get_offset() == oe_offset && it.get_vertex() == dst) {
      old_prop = OwnPropertyPreimage(accessor.get_data(it));
      found = true;
      break;
    }
  }
  if (!found)
    return false;
  ie_offset = ResolveIncomingOffset(graph_, timestamp_, src_label, dst_label,
      edge_label, src, dst, oe_offset);
  const auto timestamps = EdgeTimestampPreimage(graph_, timestamp_, src_label,
      dst_label, edge_label, src, dst, oe_offset, ie_offset);
  auto status = graph_.UpdateEdgeProperty(src_label, src, dst_label, dst,
      edge_label, oe_offset, ie_offset, col_id, value, timestamp_);
  if (!status.ok()) {
    LOG(ERROR) << "Failed to update edge property: " << status.ToString();
    return false;
  }
  undo_logs_.push(std::make_unique<UpdateEdgePropUndo>(
      src_label, dst_label, edge_label, src, dst, oe_offset, ie_offset, col_id,
      old_prop, timestamps.first, timestamps.second));
  UpdateEdgePropByOccurrenceRedo::Serialize(
      arc_, MakeEdgeOccurrenceRedo(graph_, timestamp_, src_label, dst_label,
          edge_label, src, dst, oe_offset, ie_offset), col_id, value);
  ++op_num_;
  if (fill_registry_) {
    const PhysicalEdgeIdentity edge{edge_label, src_label, dst_label, src, dst,
        oe_offset, ie_offset, GetEdgePropertyDataAtOffset(graph_, timestamp_,
            src_label, dst_label, edge_label, src, oe_offset)};
    for (const auto& maintainer : fill_registry_->GetMaintainers(edge_label, src_label, dst_label)) {
      FillMaintenanceProfiler::Callback callback_time;
      maintainer->OnEdgePropertyChanged(*this, edge, col_id, old_prop, value);
    }
  }

  return true;
}

bool UpdateTransaction::UpdateEdgePropertyBatch(
    label_t src_label, label_t dst_label, label_t edge_label, int32_t col_id,
    const std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>& updates,
    size_t num_threads, bool unique_endpoint_pairs) {
  if (updates.empty()) return true;
  if (fill_registry_)
    fill_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label, col_id);
  const bool profile =
      neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
  const auto started = std::chrono::steady_clock::now();
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_label);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_label);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_label, dst_label, edge_label);
  const auto schema = graph_.schema().get_edge_schema(src_label, dst_label, edge_label);
  if (col_id < 0 || size_t(col_id) >= schema->properties.size()) return false;
  const auto name = schema->get_property_name(col_id);
  const auto index = graph_.schema().generate_edge_label(src_label, dst_label, edge_label);
  ENSURE_EDGE_PROPERTY_NOT_DELETED(index, name);
  auto accessor = graph_.GetEdgeDataAccessor(src_label, dst_label, edge_label, col_id);
  const auto value_type = schema->properties[col_id].id();
  bool scalar = value_type != DataTypeId::kInt64 && value_type != DataTypeId::kDouble;
  if (fill_registry_)
    for (const auto& maintainer : fill_registry_->GetMaintainers(edge_label, src_label, dst_label))
      scalar |= maintainer->watches_edge_property(edge_label, src_label, dst_label, name);
  auto fallback = [&]() {
    for (const auto& [src, dst, offset, value] : updates)
      if (!UpdateEdgeProperty(src_label, src, dst_label, dst, edge_label, offset, -1, col_id, value))
        return false;
    return true;
  };
  if (scalar) return fallback();
  const auto outgoing = graph_.GetGenericOutgoingGraphView(src_label, dst_label, edge_label, timestamp_);
  const auto incoming = graph_.GetGenericIncomingGraphView(dst_label, src_label, edge_label, timestamp_);
  phmap::flat_hash_map<uint64_t, NbrIterator> reverse_slots;
  if (accessor.is_bundled()) {
    phmap::flat_hash_set<uint64_t> wanted;
    phmap::flat_hash_set<vid_t> destinations;
    wanted.reserve(updates.size());
    for (const auto& [src, dst, offset, value] : updates) {
      if (!graph_.IsValidLid(src_label, src, timestamp_) ||
          !graph_.IsValidLid(dst_label, dst, timestamp_) ||
          offset < 0 || value.type() != value_type) return false;
      if (!wanted.insert((uint64_t(src) << 32) | dst).second) return fallback();
      destinations.insert(dst);
    }
    reverse_slots.reserve(wanted.size());
    // One scan per destination replaces one reverse adjacency search per
    // update. Parallel endpoint pairs retain the scalar identity matcher.
    for (auto dst : destinations) {
      const auto adjacent = incoming.get_edges(dst);
      for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
        const auto key = (uint64_t(edge.get_vertex()) << 32) | dst;
        if (wanted.contains(key) && !reverse_slots.emplace(key, edge).second)
          return fallback();
      }
    }
    if (reverse_slots.size() != wanted.size()) return false;
  }
  // [merge] Unbundled rows are logged by occurrence ordinal (a3052448).
  // Resolving each row separately scans both endpoint lists per row, which is
  // quadratic in a hub's degree (BI4: Forum -> Country). Rows sorted by
  // (source, offset) take their outgoing ordinal from one walk of each
  // source's outgoing list. A pair with one visible outgoing slot has one
  // visible incoming slot at this writer's timestamp (both CSRs are stamped
  // together on insert, delete and abort; an unbundled property update
  // re-stamps only the outgoing slot, with this timestamp), so its incoming
  // ordinal is zero; unbundled undo never reads the incoming offset (develop
  // stored -1). Rows of parallel pairs, and rows the walk does not find,
  // keep the exact per-row helpers.
  std::vector<int64_t> walked_outgoing, walked_incoming;
  bool batched_occurrences = false;
  std::atomic<size_t> occurrence_fallbacks{0};
  if (!accessor.is_bundled()) {
    batched_occurrences = [&]() {
      if (unique_endpoint_pairs) {
        walked_outgoing.assign(updates.size(), 0);
        walked_incoming.assign(updates.size(), 0);
        return true;
      }
      walked_outgoing.assign(updates.size(), -1);
      walked_incoming.assign(updates.size(), -1);
      std::vector<uint32_t> order(updates.size());
      for (uint32_t i = 0; i < order.size(); ++i) {
        const auto& [src, dst, offset, value] = updates[i];
        if (offset < 0 || !graph_.IsValidLid(src_label, src, timestamp_) ||
            !graph_.IsValidLid(dst_label, dst, timestamp_))
          return false;
        order[i] = i;
      }
      const auto by_source_offset = [&](uint32_t a, uint32_t b) {
        return std::make_pair(std::get<0>(updates[a]), std::get<2>(updates[a])) <
               std::make_pair(std::get<0>(updates[b]), std::get<2>(updates[b]));
      };
      // Derived-relation maintenance emits rows ordered by source; then only
      // each source's few rows need ordering by offset.
      bool grouped = true;
      for (size_t i = 1; i < order.size() && grouped; ++i)
        grouped = std::get<0>(updates[i - 1]) <= std::get<0>(updates[i]);
      if (!grouped) {
        std::sort(order.begin(), order.end(), by_source_offset);
      } else {
        for (size_t first = 0; first < order.size();) {
          size_t last = first + 1;
          while (last < order.size() && std::get<0>(updates[last]) == std::get<0>(updates[first])) ++last;
          if (last - first > 1) std::sort(order.begin() + first, order.begin() + last, by_source_offset);
          first = last;
        }
      }
      phmap::flat_hash_map<vid_t, uint32_t> counts;
      for (size_t group = 0; group < order.size();) {
        const vid_t src = std::get<0>(updates[order[group]]);
        size_t group_end = group;
        while (group_end < order.size() && std::get<0>(updates[order[group_end]]) == src)
          ++group_end;
        counts.clear();
        size_t next = group;
        const auto adjacent = outgoing.get_edges(src);
        for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
          const auto rank = counts[it.get_vertex()]++;
          while (next < group_end && std::get<2>(updates[order[next]]) < it.get_offset()) ++next;
          if (next < group_end && std::get<2>(updates[order[next]]) == it.get_offset()) {
            if (std::get<1>(updates[order[next]]) == it.get_vertex())
              walked_outgoing[order[next]] = rank;
            ++next;
          }
        }
        for (size_t k = group; k < group_end; ++k) {
          const auto i = order[k];
          if (walked_outgoing[i] >= 0 && counts[std::get<1>(updates[i])] == 1)
            walked_incoming[i] = 0;
        }
        group = group_end;
      }
      return true;
    }();
  }
  const auto worker_count = std::max<size_t>(1, std::min<size_t>(num_threads,
                                                 (updates.size() + 4095) / 4096));
  std::vector<NbrIterator> slots(updates.size());
  std::vector<NbrIterator> incoming_slots(accessor.is_bundled() ? updates.size() : 0);
  std::vector<UpdateEdgePropBatchUndo::Row> old_values(updates.size());
  std::vector<size_t> identities(updates.size());
  std::vector<std::pair<uint64_t, uint64_t>> ordinals(updates.size());
  std::vector<std::exception_ptr> errors(worker_count);
  auto parallel = [&](const auto& action) {
    auto checked = [&](size_t worker) {
      try { action(worker); } catch (...) { errors[worker] = std::current_exception(); }
    };
    std::vector<std::jthread> workers;
    for (size_t worker = 1; worker < worker_count; ++worker) workers.emplace_back(checked, worker);
    checked(0);
    for (auto& worker : workers) worker.join();
    for (const auto& error : errors) if (error) std::rethrow_exception(error);
  };
  phmap::flat_hash_set<size_t> rows;
  rows.reserve(updates.size());
  // Validate the complete batch and prepare every preimage before publishing.
  auto validate = [&](size_t worker) {
  for (size_t i = updates.size() * worker / worker_count;
       i < updates.size() * (worker + 1) / worker_count; ++i) {
    const auto& [src, dst, offset, value] = updates[i];
    if (!graph_.IsValidLid(src_label, src, timestamp_) ||
        !graph_.IsValidLid(dst_label, dst, timestamp_) || value.type() != value_type || offset < 0)
      return false;
    const auto adjacent = outgoing.get_edges(src);
    const auto* begin = static_cast<const char*>(adjacent.start_ptr);
    const auto* end = static_cast<const char*>(adjacent.end_ptr);
    if (!begin || adjacent.cfg.stride <= 0 ||
        size_t(offset) >= size_t((end - begin) / adjacent.cfg.stride)) return false;
    NbrIterator slot;
    slot.init(begin + size_t(offset) * adjacent.cfg.stride, adjacent.end_ptr,
              adjacent.cfg, adjacent.timestamp, adjacent.start_ptr);
    if (slot == adjacent.end() || slot.get_offset() != offset || slot.get_vertex() != dst)
      return false;
    const auto identity = accessor.is_bundled() ? (uint64_t(src) << 32) | uint32_t(offset)
                                               : *static_cast<const size_t*>(slot.get_data_ptr());
    identities[i] = identity;
    slots[i] = slot;
    int32_t incoming_offset = -1;
    if (accessor.is_bundled()) {
      const auto reverse_slot = reverse_slots.at((uint64_t(src) << 32) | dst);
      if (reverse_slot.get_timestamp() != slot.get_timestamp() ||
          accessor.get_data(reverse_slot) != accessor.get_data(slot)) return false;
      incoming_offset = reverse_slot.get_offset();
      incoming_slots[i] = reverse_slot;
      // The reverse-table scan proved this endpoint pair is unique, so both
      // visible occurrence ranks are zero even after aborted physical slots.
    } else {
      if (batched_occurrences && walked_outgoing[i] >= 0 && walked_incoming[i] >= 0) {
        ordinals[i] = {uint64_t(walked_outgoing[i]), uint64_t(walked_incoming[i])};
      } else {
        occurrence_fallbacks.fetch_add(1, std::memory_order_relaxed);
        incoming_offset = ResolveIncomingOffset(graph_, timestamp_, src_label,
            dst_label, edge_label, src, dst, offset);
        const auto occurrence = MakeEdgeOccurrenceRedo(graph_, timestamp_,
            src_label, dst_label, edge_label, src, dst, offset, incoming_offset);
        ordinals[i] = {occurrence.outgoing_ordinal, occurrence.incoming_ordinal};
      }
    }
    old_values[i] = {src, dst, offset, incoming_offset, accessor.get_data(slot)};
  }
  return true;
  };
  std::vector<uint8_t> valid(worker_count, 0);
  parallel([&](size_t worker) { valid[worker] = validate(worker); });
  if (std::find(valid.begin(), valid.end(), 0) != valid.end()) return false;
  for (auto identity : identities)
    if (!rows.insert(identity).second) return fallback();
  const auto prepared = std::chrono::steady_clock::now();
  undo_logs_.push(std::make_unique<UpdateEdgePropBatchUndo>(
      src_label, dst_label, edge_label, col_id, std::move(old_values)));
  const auto source_keys = graph_.schema().get_vertex_primary_key(src_label);
  const auto destination_keys = graph_.schema().get_vertex_primary_key(dst_label);
  const bool fixed_records = value_type == DataTypeId::kInt64 &&
      source_keys.size() == 1 && destination_keys.size() == 1 &&
      std::get<0>(source_keys.front()).id() == DataTypeId::kInt64 &&
      std::get<0>(destination_keys.front()).id() == DataTypeId::kInt64;
  constexpr auto record_size = UpdateEdgePropByOccurrenceRedo::kInt64RecordSize;
  const auto redo_start = arc_.GetSize();
  char* redo_output = nullptr;
  if (fixed_records) {
    if (updates.size() > (std::numeric_limits<size_t>::max() - redo_start) / record_size)
      THROW_RUNTIME_ERROR("Edge property batch WAL size overflow");
    // Reserve the final bytes once. Workers encode disjoint ordinary scalar
    // records directly, avoiding temporary archives and a second full copy.
    arc_.Resize(redo_start + updates.size() * record_size);
    redo_output = arc_.GetBuffer() + redo_start;
  }
  std::vector<InArchive> redo(fixed_records ? 0 : worker_count);
  auto write = [&](size_t worker) {
    try {
      for (size_t i = updates.size() * worker / worker_count;
           i < updates.size() * (worker + 1) / worker_count; ++i) {
        const auto& [src, dst, offset, value] = updates[i];
        // Keep WAL and undo ownership on the caller; each worker stages
        // ordinary scalar redo records for disjoint, prevalidated rows.
        if (fixed_records)
          UpdateEdgePropByOccurrenceRedo::SerializeInt64(redo_output + i * record_size,
              src_label, GetVertexId(src_label, src).as_int64(), dst_label,
              GetVertexId(dst_label, dst).as_int64(), edge_label,
              ordinals[i].first, ordinals[i].second,
              col_id, value.as_int64());
        else
          UpdateEdgePropByOccurrenceRedo::Serialize(redo[worker],
              {src_label, GetVertexId(src_label, src), dst_label,
               GetVertexId(dst_label, dst), edge_label,
               ordinals[i].first, ordinals[i].second}, col_id, value);
        accessor.set_data(slots[i], value, timestamp_);
        if (accessor.is_bundled()) accessor.set_data(incoming_slots[i], value, timestamp_);
      }
    } catch (...) { errors[worker] = std::current_exception(); }
  };
  // The setters execute on worker threads, outside the caller's maintainer
  // scope. Charge the storage batch wall time once on the caller. This is a
  // conservative bound because workers also stage WAL records in this phase.
  const bool measureEdgeWriteback = FillWritebackScope::Active();
  const auto edgeWriteStarted = measureEdgeWriteback
      ? std::chrono::steady_clock::now()
      : std::chrono::steady_clock::time_point{};
  try {
    execution::MeasureFillExecutionWrite([&] { parallel(write); });
  } catch (...) {
    if (measureEdgeWriteback) FillWritebackScope::MarkUncoveredWrite();
    throw;
  }
  if (measureEdgeWriteback) {
    FillWritebackScope::RecordPhysicalWrite(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - edgeWriteStarted).count());
  }
  // The complete undo entry was installed before workers could publish.
  for (const auto& error : errors) if (error) std::rethrow_exception(error);
  for (auto& slice : redo) arc_.AddBytes(slice.GetBuffer(), slice.GetSize());
  op_num_ += updates.size();
  if (profile)
    LOG(INFO) << "EdgeBatchProfile column=" << name << " rows=" << updates.size()
              << " workers=" << worker_count << " bundled=" << accessor.is_bundled()
              << " batched_occurrences=" << batched_occurrences
              << " occurrence_fallbacks=" << occurrence_fallbacks.load()
              << " prepare_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(prepared - started).count()
              << " write_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - prepared).count();
  return true;
}

void UpdateTransaction::IngestWal(PropertyGraph& graph,
                                  const std::string& work_dir,
                                  uint32_t timestamp, char* data, size_t length,
                                  Allocator& alloc) {
  OutArchive arc;
  arc.SetSlice(data, length);
  while (!arc.Empty()) {
    OpType op_type;
    arc >> op_type;
    if (op_type == OpType::kCreateVertexType) {
      CreateVertexTypeRedo redo;
      arc >> redo;
      graph.CreateVertexType(redo.vertex_type, redo.properties,
                             redo.primary_key_names, true);
    } else if (op_type == OpType::kCreateEdgeType) {
      CreateEdgeTypeRedo redo;
      arc >> redo;
      graph.CreateEdgeType(redo.src_type, redo.dst_type, redo.edge_type,
                           redo.properties, true, redo.oe_edge_strategy,
                           redo.ie_edge_strategy);
    } else if (op_type == OpType::kInsertVertex) {
      InsertVertexRedo redo;
      arc >> redo;
      vid_t vid;
      auto& v_table = graph.get_vertex_table(redo.label);
      if (!graph.get_lid(redo.label, redo.oid, vid, timestamp) ||
          !graph.IsValidLid(redo.label, vid, timestamp)) {
        if (v_table.Size() >= v_table.Capacity()) {
          auto new_capacity = v_table.Size() < 4096
                                  ? 4096
                                  : v_table.Size() + v_table.Size() / 4;
          graph.EnsureCapacity(redo.label, new_capacity);
        }
        auto ret = graph.AddVertex(redo.label, redo.oid, redo.props, vid,
                                   timestamp, true);
        if (!ret.ok()) {
          THROW_STORAGE_EXCEPTION(
              "Failed to add vertex during WAL ingestion: " + ret.ToString());
        }
      }
    } else if (op_type == OpType::kInsertEdge) {
      InsertEdgeRedo redo;
      arc >> redo;
      vid_t src_vid, dst_vid;
      CHECK(graph.get_lid(redo.src_label, redo.src, src_vid, timestamp));
      CHECK(graph.get_lid(redo.dst_label, redo.dst, dst_vid, timestamp));
      graph.AddEdge(redo.src_label, src_vid, redo.dst_label, dst_vid,
                    redo.edge_label, redo.properties, timestamp, alloc, true);
    } else if (op_type == OpType::kUpdateVertexProp) {
      UpdateVertexPropRedo redo;
      arc >> redo;
      vid_t vid;
      CHECK(graph.get_lid(redo.label, redo.oid, vid, timestamp));
      graph.get_vertex_table(redo.label)
          .UpdateProperty(vid, redo.prop_id, redo.value, timestamp);
    } else if (op_type == OpType::kUpdateVertexPropBatch) {
      UpdateVertexPropBatchRedo redo;
      arc >> redo;
      const auto column =
          graph.GetVertexPropertyColumn(redo.label, redo.prop_id);
      for (const auto& [oid, value] : redo.updates) {
        vid_t vid;
        CHECK(graph.get_lid(redo.label, oid, vid, timestamp));
        if (column->type() == DataTypeId::kVarchar)
          column->set_any(vid, value, /*insert_safe=*/true);
        else
          graph.get_vertex_table(redo.label)
              .UpdateProperty(vid, redo.prop_id, value, timestamp);
      }
    } else if (op_type == OpType::kUpdateEdgeProp) {
      UpdateEdgePropRedo redo;
      arc >> redo;
      vid_t src_vid, dst_vid;
      CHECK(graph.get_lid(redo.src_label, redo.src, src_vid, timestamp));
      CHECK(graph.get_lid(redo.dst_label, redo.dst, dst_vid, timestamp));
      graph.UpdateEdgeProperty(redo.src_label, src_vid, redo.dst_label, dst_vid,
                               redo.edge_label, redo.oe_offset, redo.ie_offset,
                               redo.prop_id, redo.value, timestamp);
    } else if (op_type == OpType::kUpdateEdgePropByOccurrence) {
      UpdateEdgePropByOccurrenceRedo redo;
      UpdateEdgePropByOccurrenceRedo::Deserialize(arc, redo);
      vid_t src_vid, dst_vid;
      CHECK(graph.get_lid(redo.src_label, redo.src, src_vid, timestamp));
      CHECK(graph.get_lid(redo.dst_label, redo.dst, dst_vid, timestamp));
      const auto [oe_offset, ie_offset] =
          ResolveWalEdgeOccurrence(graph, timestamp, redo, src_vid, dst_vid);
      auto status = graph.UpdateEdgeProperty(
          redo.src_label, src_vid, redo.dst_label, dst_vid, redo.edge_label,
          oe_offset, ie_offset, redo.prop_id, redo.value, timestamp);
      if (!status.ok()) THROW_STORAGE_EXCEPTION(status.ToString());
    } else if (op_type == OpType::kRemoveVertex) {
      RemoveVertexRedo redo;
      arc >> redo;
      vid_t vid;
      CHECK(graph.get_lid(redo.label, redo.oid, vid, timestamp));
      graph.DeleteVertex(redo.label, vid, timestamp);
    } else if (op_type == OpType::kRemoveEdge) {
      RemoveEdgeRedo redo;
      arc >> redo;
      vid_t src_vid, dst_vid;
      CHECK(graph.get_lid(redo.src_label, redo.src, src_vid, timestamp));
      CHECK(graph.get_lid(redo.dst_label, redo.dst, dst_vid, timestamp));
      graph.DeleteEdge(redo.src_label, src_vid, redo.dst_label, dst_vid,
                       redo.edge_label, redo.oe_offset, redo.ie_offset,
                       timestamp);
    } else if (op_type == OpType::kRemoveEdgeByOccurrence) {
      RemoveEdgeByOccurrenceRedo redo;
      RemoveEdgeByOccurrenceRedo::Deserialize(arc, redo);
      vid_t src_vid, dst_vid;
      CHECK(graph.get_lid(redo.src_label, redo.src, src_vid, timestamp));
      CHECK(graph.get_lid(redo.dst_label, redo.dst, dst_vid, timestamp));
      const auto [oe_offset, ie_offset] =
          ResolveWalEdgeOccurrence(graph, timestamp, redo, src_vid, dst_vid);
      auto status = graph.DeleteEdge(redo.src_label, src_vid, redo.dst_label,
          dst_vid, redo.edge_label, oe_offset, ie_offset, timestamp);
      if (!status.ok()) THROW_STORAGE_EXCEPTION(status.ToString());
    } else if (op_type == OpType::kAddVertexProp) {
      AddVertexPropertiesRedo redo;
      arc >> redo;
      graph.AddVertexProperties(redo.vertex_type, redo.properties);
    } else if (op_type == OpType::kAddEdgeProp) {
      AddEdgePropertiesRedo redo;
      arc >> redo;
      graph.AddEdgeProperties(redo.src_type, redo.dst_type, redo.edge_type,
                              redo.properties);
    } else if (op_type == OpType::kRenameVertexProp) {
      RenameVertexPropertiesRedo redo;
      arc >> redo;
      graph.RenameVertexProperties(redo.vertex_type, redo.update_properties);
    } else if (op_type == OpType::kRenameEdgeProp) {
      RenameEdgePropertiesRedo redo;
      arc >> redo;
      graph.RenameEdgeProperties(redo.src_type, redo.dst_type, redo.edge_type,
                                 redo.update_properties);
    } else if (op_type == OpType::kDeleteVertexProp) {
      DeleteVertexPropertiesRedo redo;
      arc >> redo;
      graph.DeleteVertexProperties(redo.vertex_type, redo.delete_properties);
    } else if (op_type == OpType::kDeleteEdgeProp) {
      DeleteEdgePropertiesRedo redo;
      arc >> redo;
      graph.DeleteEdgeProperties(redo.src_type, redo.dst_type, redo.edge_type,
                                 redo.delete_properties);
    } else if (op_type == OpType::kDeleteVertexType) {
      DeleteVertexTypeRedo redo;
      arc >> redo;
      graph.DeleteVertexType(redo.vertex_type);
    } else if (op_type == OpType::kDeleteEdgeType) {
      DeleteEdgeTypeRedo redo;
      arc >> redo;
      graph.DeleteEdgeType(redo.src_type, redo.dst_type, redo.edge_type);
    } else {
      THROW_NOT_SUPPORTED_EXCEPTION("Unexpected op_type: " +
                                    std::to_string(static_cast<int>(op_type)));
    }
  }
}

void UpdateTransaction::CreateCheckpoint() {
  // Create a checkpoint for the current graph. Expect no changes are made to
  // this transaction
  if (op_num_ != 0) {
    THROW_INTERNAL_EXCEPTION(
        "Checkpoint should be created in a update "
        "transaction without any updates");
  }
  graph_.Dump();
}

bool UpdateTransaction::IsValidLid(label_t label, vid_t lid) const {
  ENSURE_VERTEX_LABEL_NOT_DELETED(label);
  return graph_.IsValidLid(label, lid, timestamp_);
}

void UpdateTransaction::release() {
  if (timestamp_ != INVALID_TIMESTAMP) {
    const auto payloadBytes = arc_.GetSize();
    arc_.Clear();
    auto& scratch = UpdateRedoBuffer();
    constexpr size_t kMaxCachedRedoPayload = size_t{32} << 20;
    if (payloadBytes <= kMaxCachedRedoPayload &&
        payloadBytes >= scratch.payload_bytes) {
      scratch.archive = std::move(arc_);
      scratch.payload_bytes = payloadBytes;
    }
    vm_.release_update_timestamp(timestamp_);
    timestamp_ = INVALID_TIMESTAMP;

    op_num_ = 0;

    deleted_vertex_labels_.clear();
    deleted_edge_labels_.clear();
    while (!undo_logs_.empty()) {
      undo_logs_.pop();
    }
  }
}

void UpdateTransaction::applyVertexTypeDeletions() {
  for (auto label : deleted_vertex_labels_) {
    auto status = graph_.DeleteVertexType(label, true);
    if (!status.ok()) {
      LOG(ERROR) << "Failed to delete vertex type " << (int32_t) label << ": "
                 << status.ToString();
    }
  }
  deleted_vertex_labels_.clear();
}

void UpdateTransaction::applyEdgeTypeDeletions() {
  for (auto& triple : deleted_edge_labels_) {
    auto status = graph_.DeleteEdgeType(
        std::get<0>(triple), std::get<1>(triple), std::get<2>(triple));
    if (!status.ok()) {
      LOG(ERROR) << "Failed to delete edge type (" << std::get<0>(triple)
                 << ", " << std::get<1>(triple) << ", " << std::get<2>(triple)
                 << "): " << status.ToString();
    }
  }
  deleted_edge_labels_.clear();
}

void UpdateTransaction::applyVertexPropDeletion() {
  for (label_t v_label = 0; v_label < deleted_vertex_properties_.size();
       ++v_label) {
    if (!graph_.schema().vertex_label_valid(v_label)) {
      continue;
    }
    auto v_label_name = graph_.schema().get_vertex_label_name(v_label);
    std::vector<std::string> prop_names;
    for (const auto& prop_name : deleted_vertex_properties_[v_label]) {
      prop_names.push_back(prop_name);
    }
    graph_.DeleteVertexProperties(v_label_name, prop_names);
  }
  deleted_vertex_properties_.clear();
}

void UpdateTransaction::applyEdgePropDeletion() {
  for (auto iter : deleted_edge_properties_) {
    uint32_t index = iter.first;
    auto& prop_names_set = iter.second;
    if (prop_names_set.empty()) {
      continue;
    }
    label_t src_label, dst_label, edge_label;
    std::tie(src_label, dst_label, edge_label) =
        graph_.schema().parse_edge_label(index);
    if (!graph_.schema().edge_triplet_valid(src_label, dst_label, edge_label)) {
      continue;
    }

    auto src_label_name = graph_.schema().get_vertex_label_name(src_label);
    auto dst_label_name = graph_.schema().get_vertex_label_name(dst_label);
    auto edge_label_name = graph_.schema().get_edge_label_name(edge_label);
    std::vector<std::string> prop_names;
    for (const auto& prop_name : prop_names_set) {
      prop_names.push_back(prop_name);
    }
    graph_.DeleteEdgeProperties(src_label_name, dst_label_name, edge_label_name,
                                prop_names);
  }
  deleted_edge_properties_.clear();
}

void UpdateTransaction::invalidate_query_cache_if_needed() {
  if (schema_changed_ && !defer_schema_refresh_) {
    pipeline_cache_.clearGlobalCache(graph_.schema().to_yaml().value());
  }
}

void StorageTPUpdateInterface::CreateCheckpoint() { txn_.CreateCheckpoint(); }

Status StorageTPUpdateInterface::BatchAddVertices(
    label_t v_label_id, std::shared_ptr<IRecordBatchSupplier> supplier) {
  return txn_.BatchAddVertices(v_label_id, std::move(supplier));
}

Status StorageTPUpdateInterface::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  return txn_.BatchAddEdges(src_label, dst_label, edge_label,
                            std::move(supplier));
}

Status StorageTPUpdateInterface::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>& edges) {
  return txn_.BatchAddEdges(src_label, dst_label, edge_label, edges);
}

Status StorageTPUpdateInterface::BatchDeleteVertices(
    label_t v_label_id, const std::vector<vid_t>& vids) {
  for (vid_t lid : vids) {
    if (!txn_.DeleteVertex(v_label_id, lid)) {
      LOG(ERROR) << "Failed to delete vertex " << lid << " of label "
                 << v_label_id << " in batch request.";
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Failed to delete vertex " + std::to_string(lid));
    }
  }
  return Status::OK();
}

Status StorageTPUpdateInterface::BatchDeleteEdges(
    label_t src_v_label_id, label_t dst_v_label_id, label_t edge_label_id,
    const std::vector<std::tuple<vid_t, vid_t>>& edges) {
  // Use the new batch transaction method that batches FILL maintainer
  // notifications (Phase 1: batch DML API).
  return txn_.BatchDeleteEdges(src_v_label_id, dst_v_label_id, edge_label_id,
                               edges);
}

Status UpdateTransaction::BatchDeleteEdges(
    label_t src_v_label_id, label_t dst_v_label_id, label_t edge_label_id,
    const std::vector<std::pair<vid_t, int32_t>>& oe_edges,
    const std::vector<std::pair<vid_t, int32_t>>& ie_edges) {
  if (fill_registry_)
    fill_registry_->AssertStagedEdgeMutationAllowed(
        edge_label_id, src_v_label_id, dst_v_label_id);
  RefreshSourceAfterMutation refresh{*this, fill_registry_};
  if (oe_edges.size() != ie_edges.size())
    return Status(StatusCode::ERR_INVALID_ARGUMENT,
                  "Physical edge batch sizes differ");
  if (oe_edges.empty()) return Status::OK();
  ENSURE_VERTEX_LABEL_NOT_DELETED(src_v_label_id);
  ENSURE_VERTEX_LABEL_NOT_DELETED(dst_v_label_id);
  ENSURE_EDGE_LABEL_NOT_DELETED(src_v_label_id, dst_v_label_id, edge_label_id);

  // Validate and resolve the entire physical batch before notifying any
  // maintainer. Equal parallel payloads need their pre-delete ranks to pair
  // outgoing and incoming offsets, just as in endpoint batch deletion.
  EdgeChangeBatch changes;
  changes.reserve(oe_edges.size());
  std::set<std::pair<vid_t, int32_t>> selected;
  for (size_t i = 0; i < oe_edges.size(); ++i) {
    const auto [src_lid, oe_offset] = oe_edges[i];
    const auto dst_lid = ie_edges[i].first;
    if (!graph_.IsValidLid(src_v_label_id, src_lid, timestamp_) ||
        !graph_.IsValidLid(dst_v_label_id, dst_lid, timestamp_) ||
        !selected.emplace(src_lid, oe_offset).second)
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Invalid or duplicate physical edge in delete batch");
    const auto ie_offset = ResolveIncomingOffset(graph_, timestamp_, src_v_label_id,
        dst_v_label_id, edge_label_id, src_lid, dst_lid, oe_offset);
    changes.push_back(MakeEdgeChange(graph_, timestamp_, EdgeChangeKind::DELETE,
        edge_label_id, src_v_label_id, dst_v_label_id, src_lid, dst_lid,
        oe_offset, ie_offset, changes.size()));
  }
  // One callback sees the complete pre-delete graph. This lets source
  // maintenance deduplicate affected anchors and traverse shared paths once.
  NotifyFillMaintainersBatch(changes);
  std::vector<std::tuple<vid_t, vid_t, int32_t, int32_t>> located;
  located.reserve(changes.size());
  for (const auto& change : changes)
    located.emplace_back(change.identity.src, change.identity.dst,
                         change.identity.oeOffset, change.identity.ieOffset);
  const auto occurrences = BatchEdgeOccurrenceRedo(graph_, timestamp_, src_v_label_id,
      dst_v_label_id, edge_label_id, located);
  for (size_t index = 0; index < changes.size(); ++index) {
    const auto& edge = changes[index].identity;
    RemoveEdgeByOccurrenceRedo::Serialize(
        arc_, occurrences[index] ? *occurrences[index] :
        MakeEdgeOccurrenceRedo(graph_, timestamp_, src_v_label_id,
            dst_v_label_id, edge_label_id, edge.src, edge.dst,
            edge.oeOffset, edge.ieOffset));
    ++op_num_;
    const auto timestamps = EdgeTimestampPreimage(graph_, timestamp_, src_v_label_id,
        dst_v_label_id, edge_label_id, edge.src, edge.dst, edge.oeOffset,
        edge.ieOffset);
    const auto status = graph_.DeleteEdge(src_v_label_id, edge.src, dst_v_label_id,
        edge.dst, edge_label_id, edge.oeOffset, edge.ieOffset, timestamp_);
    if (!status.ok()) return status;
    undo_logs_.push(std::make_unique<RemoveEdgeUndo>(src_v_label_id, dst_v_label_id,
        edge_label_id, edge.src, edge.dst, edge.oeOffset, edge.ieOffset,
        timestamps.first, timestamps.second));
  }
  return Status::OK();
}

Status StorageTPUpdateInterface::BatchDeleteEdges(
    label_t src_v_label_id, label_t dst_v_label_id, label_t edge_label_id,
    const std::vector<std::pair<vid_t, int32_t>>& oe_edges,
    const std::vector<std::pair<vid_t, int32_t>>& ie_edges) {
  return txn_.BatchDeleteEdges(src_v_label_id, dst_v_label_id, edge_label_id,
                               oe_edges, ie_edges);
}

Status StorageTPUpdateInterface::CreateVertexType(
    const std::string& name,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    const std::vector<std::string>& primary_key_names, bool error_on_conflict) {
  return txn_.CreateVertexType(name, properties, primary_key_names,
                               error_on_conflict);
}

Status StorageTPUpdateInterface::CreateEdgeType(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    bool error_on_conflict, EdgeStrategy oe_edge_strategy,
    EdgeStrategy ie_edge_strategy) {
  return txn_.CreateEdgeType(src_type, dst_type, edge_type, properties,
                             error_on_conflict, oe_edge_strategy,
                             ie_edge_strategy);
}

Status StorageTPUpdateInterface::AddVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  return txn_.AddVertexProperties(vertex_type_name, add_properties,
                                  error_on_conflict);
}

Status StorageTPUpdateInterface::AddEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  return txn_.AddEdgeProperties(src_type, dst_type, edge_type, add_properties,
                                error_on_conflict);
}

Status StorageTPUpdateInterface::RenameVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  return txn_.RenameVertexProperties(vertex_type_name, rename_properties,
                                     error_on_conflict);
}
Status StorageTPUpdateInterface::RenameEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  return txn_.RenameEdgeProperties(src_type, dst_type, edge_type,
                                   rename_properties, error_on_conflict);
}

Status StorageTPUpdateInterface::DeleteVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  return txn_.DeleteVertexProperties(vertex_type_name, delete_properties,
                                     error_on_conflict);
}

Status StorageTPUpdateInterface::DeleteEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  return txn_.DeleteEdgeProperties(src_type, dst_type, edge_type,
                                   delete_properties, error_on_conflict);
}

Status StorageTPUpdateInterface::DeleteVertexType(
    const std::string& vertex_type_name, bool error_on_conflict) {
  return txn_.DeleteVertexType(vertex_type_name, error_on_conflict);
}

Status StorageTPUpdateInterface::DeleteEdgeType(const std::string& src_type,
                                                const std::string& dst_type,
                                                const std::string& edge_type,
                                                bool error_on_conflict) {
  return txn_.DeleteEdgeType(src_type, dst_type, edge_type, error_on_conflict);
}

}  // namespace neug
