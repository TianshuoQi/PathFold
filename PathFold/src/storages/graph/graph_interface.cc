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

#include "neug/storages/graph/graph_interface.h"

#include <arrow/array.h>
#include <chrono>
#include <cstdlib>
#include <string_view>
#include <set>

#include "neug/fill/config.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/storages/loader/loader_utils.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/transaction/fill_index_maintenance.h"

namespace neug {

namespace {
using FillMaintainers = std::vector<std::shared_ptr<PatternMaterializedIndex>>;

FillMaintainers subscribers(FillIndexMaintenanceRegistry* registry,
                            label_t edge, label_t src, label_t dst,
                            bool inserted) {
  if (!registry) return {};
  return inserted ? registry->GetMaintainers(edge, src, dst)
                  : registry->GetMaintainersCached(edge, src, dst);
}

std::vector<PhysicalEdgeIdentity> snapshotPhysicalEdges(
    PropertyGraph& graph, timestamp_t timestamp, label_t srcLabel,
    label_t dstLabel, label_t edgeLabel) {
  std::vector<PhysicalEdgeIdentity> edges;
  const auto view = graph.GetGenericOutgoingGraphView(
      srcLabel, dstLabel, edgeLabel, timestamp);
  graph.GetVertexSet(srcLabel, timestamp).foreach_vertex([&](vid_t src) {
    const auto adjacent = view.get_edges(src);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
      edges.push_back({edgeLabel, srcLabel, dstLabel, src, it.get_vertex(),
                       it.get_offset(), -1, it.get_data_ptr()});
  });
  return edges;
}

[[maybe_unused]] std::vector<PhysicalEdgeIdentity> insertedPhysicalEdges(
    PropertyGraph& graph, timestamp_t timestamp, label_t srcLabel,
    label_t dstLabel, label_t edgeLabel,
    const std::vector<PhysicalEdgeIdentity>& before) {
  const std::set<PhysicalEdgeIdentity> existing(before.begin(), before.end());
  auto after = snapshotPhysicalEdges(graph, timestamp, srcLabel, dstLabel, edgeLabel);
  std::erase_if(after, [&](const auto& edge) { return existing.contains(edge); });
  return after;
}

void notifyPhysicalEdges(FillIndexMaintenanceRegistry* registry,
                         PropertyGraph& graph, timestamp_t timestamp,
                         Allocator& allocator, FillMaintainers maintainers,
                         const std::vector<PhysicalEdgeIdentity>& edges,
                         bool inserted) {
  if (!registry || maintainers.empty() || edges.empty()) return;
  maintainers = registry->OrderMaintainersForMutation(maintainers, inserted);
  EdgeChangeBatch changes;
  changes.reserve(edges.size());
  std::set<PhysicalEdgeIdentity> seen;
  for (const auto& edge : edges) {
    if (!seen.insert(edge).second) continue;
    EdgeChange change;
    change.kind = inserted ? EdgeChangeKind::INSERT : EdgeChangeKind::DELETE;
    change.identity = edge;
    change.propertyData = edge.propertyData;
    change.eventId = changes.size();
    changes.push_back(std::move(change));
  }
  for (const auto& maintainer : maintainers) {
    const auto start = std::chrono::steady_clock::now();
    {
      FillWritebackScope writeback(registry, maintainer->target_name(),
          inserted ? FillWritebackKind::Insert : FillWritebackKind::Delete);
      if (inserted)
        maintainer->OnEdgesBatchInserted(graph, timestamp, changes, allocator);
      else
        maintainer->OnEdgesBatchDeleted(graph, timestamp, changes, &allocator);
    }
    registry->RecordMaintenanceTime(
        maintainer->target_name(), inserted,
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count());
  }
}
}  // namespace

Status StorageAPUpdateInterface::transactional(
    const std::function<Status(StorageTPUpdateInterface&)>& action) {
  if (transaction_) {
    StorageTPUpdateInterface writer(*transaction_);
    return action(writer);
  }
  EmbeddedTransaction transaction(graph_, alloc_, nullptr,
                                  fill_registry_, timestamp_);
  Status status = Status::OK();
  try {
    status = action(transaction.storage);
  } catch (const std::exception& error) {
    // A failing FILL maintainer must not escape the embedded write: roll the
    // whole mutation back (base edges and index writes) and report it.
    transaction.transaction.Abort();
    return Status(StatusCode::ERR_INTERNAL_ERROR,
                  std::string("Embedded mutation aborted: ") + error.what());
  }
  if (!status.ok()) {
    transaction.transaction.Abort();
    return status;
  }
  if (!transaction.transaction.Commit())
    return Status(StatusCode::ERR_INTERNAL_ERROR,
                  "Embedded mutation commit failed");
  return status;
}

void StorageAPUpdateInterface::NotifyFillMaintainers(
    label_t edge_label, label_t src_label, label_t dst_label,
    vid_t src, vid_t dst, bool is_insert) {
  NotifyFillMaintainersBatch(edge_label, src_label, dst_label, {{src, dst}}, is_insert);
}

void StorageAPUpdateInterface::NotifyFillMaintainersBatch(
    label_t edge_label, label_t src_label, label_t dst_label,
    const std::vector<std::pair<vid_t, vid_t>>& endpoints, bool is_insert) {
  auto maintainers = subscribers(fill_registry_, edge_label, src_label, dst_label, is_insert);
  if (maintainers.empty() || endpoints.empty()) return;
  const std::set<std::pair<vid_t, vid_t>> selected(endpoints.begin(), endpoints.end());
  auto edges = snapshotPhysicalEdges(graph_, timestamp_, src_label, dst_label, edge_label);
  std::erase_if(edges, [&](const auto& edge) { return !selected.contains({edge.src, edge.dst}); });
  notifyPhysicalEdges(fill_registry_, graph_, timestamp_, alloc_, std::move(maintainers),
                      edges, is_insert);
}

void StorageAPUpdateInterface::UpdateVertexProperty(label_t label, vid_t lid,
                                                    int col_id,
                                                    const Property& value) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedVertexMutationAllowed(label, col_id);

  auto status = transactional([&](StorageTPUpdateInterface& writer) {
    writer.UpdateVertexProperty(label, lid, col_id, value);
    return Status::OK();
  });
  if (!status.ok())
    THROW_RUNTIME_ERROR(status.ToString());
}

void StorageAPUpdateInterface::UpdateEdgeProperty(
    label_t src_label, vid_t src, label_t dst_label, vid_t dst,
    label_t edge_label, int32_t oe_offset, int32_t ie_offset, int32_t col_id,
    const Property& value) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label, col_id);

  auto status = transactional([&](StorageTPUpdateInterface& writer) {
    writer.UpdateEdgeProperty(src_label, src, dst_label, dst, edge_label,
                              oe_offset, ie_offset, col_id, value);
    return Status::OK();
  });
  if (!status.ok())
    THROW_RUNTIME_ERROR(status.ToString());
}

Status StorageAPUpdateInterface::SetEdgeProperties(
    label_t src_label, label_t dst_label, label_t edge_label,
    std::vector<std::string> property_names,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  if (staged_guard_registry_) for (const auto& property : property_names)
    staged_guard_registry_->AssertStagedEdgePropertyAllowed(schema(), edge_label, src_label, dst_label, property);

  for (const auto& maintainer : subscribers(
           fill_registry_, edge_label, src_label, dst_label, true)) {
    for (const auto& property : property_names) {
      if (maintainer->watches_edge_property(edge_label, src_label, dst_label, property))
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Bulk FILL cannot overwrite an edge property used by another "
                      "incremental index; use per-edge property updates.");
    }
  }
  return graph_.SetEdgeProperties(src_label, dst_label, edge_label,
                                  std::move(property_names),
                                  std::move(supplier));
}

Status StorageAPUpdateInterface::BatchUpdateEdgePropertiesConstant(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::string>& property_names,
    const std::vector<Property>& values, size_t requested_worker_count) {
  if (staged_guard_registry_) for (const auto& property : property_names)
    staged_guard_registry_->AssertStagedEdgePropertyAllowed(schema(), edge_label, src_label, dst_label, property);

  if (fill_registry_ &&
      !fill_registry_->GetMaintainers(edge_label, src_label, dst_label).empty()) {
    return transactional([&](StorageTPUpdateInterface& writer) {
    // A watched edge update is a sequence of complete old/new transitions.
    // Writing the entire column first loses the old images of witnesses that
    // contain more than one updated edge.
    if (property_names.size() != values.size()) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Edge property names and values have different sizes.");
    }
    const auto names = schema().get_edge_property_names(
        src_label, dst_label, edge_label);
    const auto types = schema().get_edge_properties(
        src_label, dst_label, edge_label);
    std::vector<int32_t> columns;
    for (size_t i = 0; i < property_names.size(); ++i) {
      auto it = std::find(names.begin(), names.end(), property_names[i]);
      if (it == names.end() ||
          types[std::distance(names.begin(), it)].id() != values[i].type()) {
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Invalid edge property or type: " + property_names[i]);
      }
      columns.push_back(std::distance(names.begin(), it));
    }
    std::vector<PhysicalEdgeIdentity> edges;
    auto outgoing = GetGenericOutgoingGraphView(src_label, dst_label, edge_label);
    auto incoming = GetGenericIncomingGraphView(dst_label, src_label, edge_label);
    std::set<std::tuple<vid_t, vid_t, int32_t>> paired_incoming;
    GetVertexSet(src_label).foreach_vertex([&](vid_t src) {
      auto adjacent = outgoing.get_edges(src);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        auto dst = it.get_vertex();
        auto incoming_edges = incoming.get_edges(dst);
        int32_t ie_offset = -1;
        for (auto reverse = incoming_edges.begin(); reverse != incoming_edges.end();
             ++reverse) {
          if (reverse.get_vertex() != src ||
              paired_incoming.contains({src, dst, reverse.get_offset()})) {
            continue;
          }
          bool same_properties = true;
          for (size_t p = 0; p < types.size(); ++p) {
            const auto accessor = graph_.GetEdgeDataAccessor(
                src_label, dst_label, edge_label, p);
            if (!(accessor.get_data(it) == accessor.get_data(reverse))) {
              same_properties = false;
              break;
            }
          }
          if (same_properties) {
            ie_offset = reverse.get_offset();
            paired_incoming.emplace(src, dst, ie_offset);
            break;
          }
        }
        if (ie_offset < 0) {
          THROW_RUNTIME_ERROR("Cannot pair the incoming physical edge for update.");
        }
        edges.push_back({edge_label, src_label, dst_label, src, dst,
                         it.get_offset(), ie_offset});
      }
    });
    for (const auto& edge : edges) {
      for (size_t i = 0; i < columns.size(); ++i) {
        writer.UpdateEdgeProperty(src_label, edge.src, dst_label, edge.dst, edge_label,
                           edge.oeOffset, edge.ieOffset, columns[i], values[i]);
      }
    }
    return Status::OK();
    });
  }
  return graph_.BatchUpdateEdgePropertiesConstant(
      src_label, dst_label, edge_label, property_names, values, timestamp_,
      requested_worker_count);
}

Status StorageAPUpdateInterface::BatchUpdateEdgePropertyForFill(
    label_t src_label, label_t dst_label, label_t edge_label, int32_t col_id,
    const std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>& updates,
    size_t num_threads) {
  return transactional([&](StorageTPUpdateInterface& writer) {
    if (!writer.GetTransaction().UpdateEdgePropertyBatch(
            src_label, dst_label, edge_label, col_id, updates, num_threads))
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Batch FILL edge property update failed");
    return Status::OK();
  });
}

Status StorageAPUpdateInterface::ResetVertexPropertiesForFill(
    label_t v_label, const std::vector<std::string>& property_names) {
  if (transaction_ != nullptr)
    return Status(StatusCode::ERR_INVALID_ARGUMENT,
                  "Fast FILL reset requires an idle AP graph");
  const auto names = schema().get_vertex_property_names(v_label);
  const auto types = schema().get_vertex_properties_id(v_label);
  std::vector<std::pair<int32_t, Property>> defaults;
  defaults.reserve(property_names.size());
  for (const auto& name : property_names) {
    auto it = std::find(names.begin(), names.end(), name);
    if (it == names.end())
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Unknown FILL target property: " + name);
    const auto col = static_cast<int32_t>(std::distance(names.begin(), it));
    if (fill_registry_ &&
        !fill_registry_->GetVertexPropMaintainers(v_label, col).empty())
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Fast FILL reset cannot bypass a property maintainer");
    defaults.emplace_back(col, get_default_value(types[col]));
  }
  Status status = Status::OK();
  graph_.GetVertexSet(v_label, timestamp_).foreach_vertex([&](vid_t vertex) {
    for (const auto& [col, value] : defaults) {
      if (status.ok())
        status = graph_.UpdateVertexProperty(v_label, vertex, col,
                                             value, timestamp_);
    }
  });
  return status;
}

Status StorageAPUpdateInterface::BatchUpdateVertexProperties(
    label_t v_label, std::vector<std::string> property_names,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  if (staged_guard_registry_) for (const auto& property : property_names)
    staged_guard_registry_->AssertStagedVertexPropertyAllowed(schema(), v_label, property);

  // This API performs raw column writes for bulk FILL. It cannot maintain a
  // dependent materialization without preserving each row's before-image.
  if (fill_registry_) {
    const auto names = schema().get_vertex_property_names(v_label);
    for (const auto& name : property_names) {
      auto it = std::find(names.begin(), names.end(), name);
      if (it != names.end() &&
          !fill_registry_->GetVertexPropMaintainers(
              v_label, std::distance(names.begin(), it)).empty()) {
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Bulk FILL cannot overwrite a property used by another "
                      "incremental index; use per-row property updates.");
      }
    }
  }
  return graph_.BatchUpdateVertexProperties(v_label, std::move(property_names),
                                            std::move(supplier), timestamp_);
}

bool StorageAPUpdateInterface::AddVertex(label_t label, const Property& id,
                                         const std::vector<Property>& props,
                                         vid_t& vid) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedVertexMutationAllowed(label);

  return transactional([&](StorageTPUpdateInterface& writer) {
           return writer.AddVertex(label, id, props, vid)
                      ? Status::OK()
                      : Status(StatusCode::ERR_INVALID_ARGUMENT,
                               "AddVertex failed");
         })
      .ok();
}

bool StorageAPUpdateInterface::AddEdge(
    label_t src_label, vid_t src, label_t dst_label, vid_t dst,
    label_t edge_label, const std::vector<Property>& properties) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  return transactional([&](StorageTPUpdateInterface& writer) {
           return writer.AddEdge(src_label, src, dst_label, dst, edge_label,
                                 properties)
                      ? Status::OK()
                      : Status(StatusCode::ERR_INVALID_ARGUMENT,
                               "AddEdge failed");
         })
      .ok();
}

void StorageAPUpdateInterface::CreateCheckpoint() { graph_.Dump(); }

Status StorageAPUpdateInterface::BatchAddVertices(
    label_t v_label_id, std::shared_ptr<IRecordBatchSupplier> supplier) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedVertexMutationAllowed(v_label_id);

  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.BatchAddVertices(v_label_id, supplier);
  });
}

Status StorageAPUpdateInterface::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.BatchAddEdges(src_label, dst_label, edge_label, supplier);
  });
}

Status StorageAPUpdateInterface::BatchAddEdgesFreshFill(
    label_t src_label, label_t dst_label, label_t edge_label,
    std::shared_ptr<IRecordBatchSupplier> supplier) {
  if (transaction_ ||
      (fill_registry_ && !fill_registry_->GetMaintainers(
          edge_label, src_label, dst_label).empty()) ||
      graph_.get_edge_table(src_label, dst_label, edge_label).Size() != 0)
    return BatchAddEdges(src_label, dst_label, edge_label, std::move(supplier));
  return graph_.BatchAddEdges(src_label, dst_label, edge_label,
                              std::move(supplier));
}

Status StorageAPUpdateInterface::BatchAddEdgesByInternalIds(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<vid_t>& src_lids,
    const std::vector<vid_t>& dst_lids,
    const std::vector<size_t>* edge_chunk_ends,
    const std::vector<std::vector<uint32_t>>* out_degree_chunks,
    const std::vector<std::vector<uint32_t>>* in_degree_chunks,
    size_t requested_worker_count) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);
  if (src_lids.size() != dst_lids.size())
    return Status(StatusCode::ERR_INVALID_ARGUMENT, "Endpoint count mismatch");
  if (!schema().get_edge_properties(src_label, dst_label, edge_label).empty())
    return Status(StatusCode::ERR_INVALID_ARGUMENT,
                  "Internal-ID batch requires a property-free target");
  const char* fresh_fill =
      neug::fill::env(neug::fill::Flag::BenchmarkFastFreshRelFill);
  if (fresh_fill && std::string_view(fresh_fill) == "1" && !transaction_ &&
      (!fill_registry_ || fill_registry_->GetMaintainers(
          edge_label, src_label, dst_label).empty()) &&
      graph_.get_edge_table(src_label, dst_label, edge_label).Size() == 0)
    return graph_.BatchAddEdgesByInternalIds(
        src_label, dst_label, edge_label, src_lids, dst_lids, edge_chunk_ends,
        out_degree_chunks, in_degree_chunks, requested_worker_count);
  std::vector<std::pair<vid_t, vid_t>> edges;
  edges.reserve(src_lids.size());
  for (size_t i = 0; i < src_lids.size(); ++i)
    edges.emplace_back(src_lids[i], dst_lids[i]);
  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.GetTransaction().BatchAddEdges(src_label, dst_label,
                                                 edge_label, edges);
  });
}

Status StorageAPUpdateInterface::BatchAddEdges(
    label_t src_label, label_t dst_label, label_t edge_label,
    const std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>>& edges) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label, src_label, dst_label);

  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.BatchAddEdges(src_label, dst_label, edge_label, edges);
  });
}

Status StorageAPUpdateInterface::BatchApplyEdgeUpdates(
    const std::vector<EdgeUpdateGroup>& groups) {
  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.GetTransaction().BatchApplyEdgeUpdates(groups);
  });
}

Status StorageAPUpdateInterface::BatchDeleteVertices(
    label_t v_label_id, const std::vector<vid_t>& vids) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedVertexMutationAllowed(v_label_id);

  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.BatchDeleteVertices(v_label_id, vids);
  });
}

Status StorageAPUpdateInterface::BatchDeleteEdges(
    label_t src_v_label_id, label_t dst_v_label_id, label_t edge_label_id,
    const std::vector<std::tuple<vid_t, vid_t>>& endpoints) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label_id, src_v_label_id, dst_v_label_id);

  return transactional([&](StorageTPUpdateInterface& writer) {
    // Endpoint deletion removes every parallel edge, whereas the physical
    // offset overload below removes only the selected records.
    const std::set<std::tuple<vid_t, vid_t>> unique(endpoints.begin(),
                                                    endpoints.end());
    const std::vector<std::tuple<vid_t, vid_t>> selected(unique.begin(),
                                                         unique.end());
    return writer.GetTransaction().BatchDeleteEdges(
        src_v_label_id, dst_v_label_id, edge_label_id, selected, true);
  });
}

Status StorageAPUpdateInterface::BatchDeleteEdges(
    label_t src_v_label_id, label_t dst_v_label_id, label_t edge_label_id,
    const std::vector<std::pair<vid_t, int32_t>>& oe_edges,
    const std::vector<std::pair<vid_t, int32_t>>& ie_edges) {
  if (staged_guard_registry_) staged_guard_registry_->AssertStagedEdgeMutationAllowed(edge_label_id, src_v_label_id, dst_v_label_id);

  return transactional([&](StorageTPUpdateInterface& writer) {
    return writer.BatchDeleteEdges(src_v_label_id, dst_v_label_id,
                                   edge_label_id, oe_edges, ie_edges);
  });
}

Status StorageAPUpdateInterface::CreateVertexType(
    const std::string& name,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    const std::vector<std::string>& primary_key_names, bool error_on_conflict) {
  return graph_.CreateVertexType(name, properties, primary_key_names,
                                 error_on_conflict);
}

Status StorageAPUpdateInterface::CreateEdgeType(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>& properties,
    bool error_on_conflict, EdgeStrategy oe_edge_strategy,
    EdgeStrategy ie_edge_strategy) {
  return graph_.CreateEdgeType(src_type, dst_type, edge_type, properties,
                               error_on_conflict, oe_edge_strategy,
                               ie_edge_strategy);
}

Status StorageAPUpdateInterface::AddVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  return graph_.AddVertexProperties(vertex_type_name, add_properties,
                                    error_on_conflict);
}

Status StorageAPUpdateInterface::AddEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::tuple<DataType, std::string, Property>>&
        add_properties,
    bool error_on_conflict) {
  return graph_.AddEdgeProperties(src_type, dst_type, edge_type, add_properties,
                                  error_on_conflict);
}

Status StorageAPUpdateInterface::RenameVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  if (staged_guard_registry_ && schema().contains_vertex_label(vertex_type_name)) for (const auto& property : rename_properties) {
    const auto label = schema().get_vertex_label_id(vertex_type_name);
    staged_guard_registry_->AssertStagedVertexPropertyAllowed(schema(), label, property.first);
    staged_guard_registry_->AssertStagedVertexPropertyAllowed(schema(), label, property.second);
  }

  return graph_.RenameVertexProperties(vertex_type_name, rename_properties,
                                       error_on_conflict);
}

Status StorageAPUpdateInterface::RenameEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::pair<std::string, std::string>>& rename_properties,
    bool error_on_conflict) {
  if (staged_guard_registry_ && schema().exist(src_type, dst_type, edge_type)) for (const auto& property : rename_properties) {
    staged_guard_registry_->AssertStagedEdgePropertyAllowed(schema(), schema().get_edge_label_id(edge_type),
        schema().get_vertex_label_id(src_type), schema().get_vertex_label_id(dst_type), property.first);
    staged_guard_registry_->AssertStagedEdgePropertyAllowed(schema(), schema().get_edge_label_id(edge_type),
        schema().get_vertex_label_id(src_type), schema().get_vertex_label_id(dst_type), property.second);
  }

  return graph_.RenameEdgeProperties(src_type, dst_type, edge_type,
                                     rename_properties, error_on_conflict);
}

Status StorageAPUpdateInterface::DeleteVertexProperties(
    const std::string& vertex_type_name,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  // Removing any column can renumber a staged source property.
  if (staged_guard_registry_ && schema().contains_vertex_label(vertex_type_name)) staged_guard_registry_->AssertStagedVertexMutationAllowed(schema().get_vertex_label_id(vertex_type_name));
  if (staged_guard_registry_ && schema().contains_vertex_label(vertex_type_name)) for (const auto& property : delete_properties)
    staged_guard_registry_->AssertStagedVertexPropertyAllowed(schema(), schema().get_vertex_label_id(vertex_type_name), property);

  return graph_.DeleteVertexProperties(vertex_type_name, delete_properties,
                                       error_on_conflict);
}

Status StorageAPUpdateInterface::DeleteEdgeProperties(
    const std::string& src_type, const std::string& dst_type,
    const std::string& edge_type,
    const std::vector<std::string>& delete_properties, bool error_on_conflict) {
  // Removing any column can renumber a staged source property.
  if (staged_guard_registry_ && schema().exist(src_type, dst_type, edge_type)) staged_guard_registry_->AssertStagedEdgeMutationAllowed(schema().get_edge_label_id(edge_type),
      schema().get_vertex_label_id(src_type), schema().get_vertex_label_id(dst_type));
  if (staged_guard_registry_ && schema().exist(src_type, dst_type, edge_type)) for (const auto& property : delete_properties)
    staged_guard_registry_->AssertStagedEdgePropertyAllowed(schema(), schema().get_edge_label_id(edge_type),
        schema().get_vertex_label_id(src_type), schema().get_vertex_label_id(dst_type), property);

  return graph_.DeleteEdgeProperties(src_type, dst_type, edge_type,
                                     delete_properties, error_on_conflict);
}

Status StorageAPUpdateInterface::DeleteVertexType(
    const std::string& vertex_type_name, bool error_on_conflict) {
  if (staged_guard_registry_ && schema().contains_vertex_label(vertex_type_name)) staged_guard_registry_->AssertStagedVertexMutationAllowed(schema().get_vertex_label_id(vertex_type_name));

  return graph_.DeleteVertexType(vertex_type_name, error_on_conflict);
}

Status StorageAPUpdateInterface::DeleteEdgeType(const std::string& src_type,
                                                const std::string& dst_type,
                                                const std::string& edge_type,
                                                bool error_on_conflict) {
  if (staged_guard_registry_ && schema().exist(src_type, dst_type, edge_type)) staged_guard_registry_->AssertStagedEdgeMutationAllowed(schema().get_edge_label_id(edge_type),
      schema().get_vertex_label_id(src_type), schema().get_vertex_label_id(dst_type));

  return graph_.DeleteEdgeType(src_type, dst_type, edge_type,
                               error_on_conflict);
}

}  // namespace neug
