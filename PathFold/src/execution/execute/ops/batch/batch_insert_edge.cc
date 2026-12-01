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

#include "neug/execution/execute/ops/batch/batch_insert_edge.h"
#include "neug/execution/utils/fill_writeback_recorder.h"
#include "neug/compiler/common/constants.h"
#include "neug/execution/common/columns/internal_edge_columns.h"
#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/pb_utils.h"
#include "neug/utils/property/property.h"
#include "neug/utils/encoder.h"
#include <algorithm>
#include <cstdlib>
#include <set>
#include <string_view>

namespace neug {
class IRecordBatchSupplier;
class PropertyGraph;

namespace execution {
class OprTimer;

namespace ops {

class BatchInsertEdgeOpr : public IOperator {
 public:
  BatchInsertEdgeOpr(
      const label_t& edge_label_id, const label_t& src_label_id,
      const label_t& dst_label_id, const std::vector<DataTypeId>& e_prop,
      const std::vector<std::pair<int32_t, std::string>>& prop_mappings,
      const std::vector<std::pair<int32_t, std::string>>& src_vertex_bindings,
      const std::vector<std::pair<int32_t, std::string>>& dst_vertex_bindings,
      std::vector<std::pair<std::string, DataType>> internal_properties,
      std::string src_type_name, std::string dst_type_name,
      std::string edge_type_name, bool createIndex = false)
      : edge_label_id_(edge_label_id),
        src_label_id_(src_label_id),
        dst_label_id_(dst_label_id),
        e_prop_(e_prop),
        prop_mappings_(prop_mappings),
        src_vertex_bindings_(src_vertex_bindings),
        dst_vertex_bindings_(dst_vertex_bindings),
        internal_properties_(std::move(internal_properties)),
        src_type_name_(std::move(src_type_name)),
        dst_type_name_(std::move(dst_type_name)),
        edge_type_name_(std::move(edge_type_name)),
        createIndex_(createIndex) {}

  std::string get_operator_name() const override {
    return "BatchInsertEdgeOpr";
  }

  neug::result<Context> Eval(IStorageInterface& graph, const ParamsMap& params,
                             Context&& ctx, OprTimer* timer) override;

 private:
  label_t edge_label_id_, src_label_id_, dst_label_id_;
  std::vector<DataTypeId> e_prop_;
  std::vector<std::pair<int32_t, std::string>> prop_mappings_,
      src_vertex_bindings_, dst_vertex_bindings_;
  std::vector<std::pair<std::string, DataType>> internal_properties_;
  std::string src_type_name_, dst_type_name_, edge_type_name_;
  bool createIndex_;
};

neug::result<Context> BatchInsertEdgeOpr::Eval(
    IStorageInterface& graph_interface, const ParamsMap& params, Context&& ctx,
    OprTimer* timer) {
  if (timer) timer->mark_fill_writeback_covered();
  auto& graph = dynamic_cast<StorageUpdateInterface&>(graph_interface);
  if (createIndex_ && prop_mappings_.size() >= 2) {
    // A27: reject ambiguous endpoint rows before modifying schema or values.
    const auto source_keys = ctx.get(prop_mappings_[0].first);
    const auto target_keys = ctx.get(prop_mappings_[1].first);
    if (source_keys->elem_type().id() == DataTypeId::kInt64 &&
        target_keys->elem_type().id() == DataTypeId::kInt64 &&
        !source_keys->is_optional() && !target_keys->is_optional()) {
      std::vector<std::pair<int64_t, int64_t>> keys;
      keys.reserve(ctx.row_num());
      for (size_t row = 0; row < ctx.row_num(); ++row)
        keys.emplace_back(source_keys->get_elem(row).GetValue<int64_t>(),
                          target_keys->get_elem(row).GetValue<int64_t>());
      std::sort(keys.begin(), keys.end());
      if (std::adjacent_find(keys.begin(), keys.end()) != keys.end())
        THROW_RUNTIME_ERROR("REL FILL requires one source row per endpoint key");
    } else {
      std::set<std::pair<std::string, std::string>> keys;
      for (size_t row = 0; row < ctx.row_num(); ++row) {
        std::vector<char> left, right;
        Encoder source(left), target(right);
        encode_value(source_keys->get_elem(row), source);
        encode_value(target_keys->get_elem(row), target);
        if (!keys.emplace(std::string(left.begin(),left.end()),
                          std::string(right.begin(),right.end())).second)
          THROW_RUNTIME_ERROR("REL FILL requires one source row per endpoint key");
      }
    }
  }
  const auto fill_mode=params.find(kInternalEnableFillRootLookupParam);
  const bool is_fill=fill_mode!=params.end()&&fill_mode->second.GetValue<bool>();
  if (!createIndex_ && (is_fill || !internal_properties_.empty())) {
    // A derived aggregate has one owned row per endpoint group. Appending it
    // to user-created rows would make later endpoint-based maintenance
    // ambiguous. Reject before adding schema state or writing any rows.
    bool has_edges = false;
    auto view = graph.GetGenericOutgoingGraphView(
        src_label_id_, dst_label_id_, edge_label_id_);
    graph.GetVertexSet(src_label_id_).foreach_vertex([&](vid_t src) {
      auto edges = view.get_edges(src);
      has_edges |= edges.begin() != edges.end();
    });
    if (has_edges) {
      RETURN_STATUS_ERROR_IF_NOT_OK(Status(
          StatusCode::ERR_INVALID_ARGUMENT,
          "Derived aggregate FILL requires an empty target relationship table."));
    }
  }
  if (!internal_properties_.empty()) {
    std::vector<std::tuple<DataType, std::string, Property>> properties;
    properties.reserve(internal_properties_.size());
    for (const auto& [name, type] : internal_properties_) {
      properties.emplace_back(type, name, get_default_value(type.id()));
    }
    {
      ScopedFillWriteback writeback(timer);
      RETURN_STATUS_ERROR_IF_NOT_OK(graph.AddEdgeProperties(
          src_type_name_, dst_type_name_, edge_type_name_, properties,
          /*error_on_conflict=*/false));
    }
  }
  if (createIndex_) {
    auto* embedded=dynamic_cast<StorageAPUpdateInterface*>(&graph);
    if (!embedded)
      THROW_RUNTIME_ERROR("FILL property construction requires embedded execution");
    std::vector<std::string> names;
    std::vector<Property> defaults;
    auto schema=graph.schema().get_edge_schema(src_label_id_,dst_label_id_,edge_label_id_);
    const auto& declared_defaults = schema->get_default_property_values();
    for(size_t i=2;i<prop_mappings_.size();++i) {
      names.push_back(prop_mappings_[i].second);
      // Reset the complete carrier domain to its declared absence value;
      // mapped source groups overwrite it below. Private state declares zero.
      defaults.push_back(declared_defaults.at(schema->get_property_index(names.back())));
    }
    if (!names.empty()) {
      ScopedFillWritebackCapture writeback(timer);
      RETURN_STATUS_ERROR_IF_NOT_OK(embedded->BatchUpdateEdgePropertiesConstant(
          src_label_id_,dst_label_id_,edge_label_id_,names,defaults,8));
    }
  }
  std::vector<std::pair<int32_t, std::string>>
      total_mappings;  // include prop_mappings and src/dst vertex bindings
  for (const auto& mapping : src_vertex_bindings_) {
    total_mappings.emplace_back(mapping);
  }
  for (const auto& mapping : dst_vertex_bindings_) {
    total_mappings.emplace_back(mapping);
  }
  for (const auto& mapping : prop_mappings_) {
    total_mappings.emplace_back(mapping);
  }

  if (!createIndex_ && !internal_properties_.empty() &&
      total_mappings.size() >= 2) {
    // Relationship-group children share a property schema. A prior FILL on
    // another child may have added hidden state not present in this source.
    // Align by name and initialize only those unrelated internal columns.
    const auto& names = graph.schema().get_edge_property_names(
        src_label_id_, dst_label_id_, edge_label_id_);
    const auto& types = graph.schema().get_edge_properties(
        src_label_id_, dst_label_id_, edge_label_id_);
    auto aligned = std::vector<std::pair<int32_t, std::string>>(
        total_mappings.begin(), total_mappings.begin() + 2);
    for (size_t i = 0; i < names.size(); ++i) {
      auto found = std::find_if(
          total_mappings.begin() + 2, total_mappings.end(),
          [&](const auto& mapping) { return mapping.second == names[i]; });
      if (found != total_mappings.end()) {
        aligned.push_back(*found);
        continue;
      }
      if (!names[i].starts_with(
              common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
          types[i].id() != DataTypeId::kInt64)
        THROW_RUNTIME_ERROR(
            "Missing public relationship property in FILL source: " + names[i]);
      ValueColumnBuilder<int64_t> zero;
      for (size_t row = 0; row < ctx.row_num(); ++row)
        zero.push_back_opt(0);
      const auto tag = static_cast<int32_t>(ctx.columns.size());
      ctx.set(tag, zero.finish());
      aligned.emplace_back(tag, names[i]);
    }
    total_mappings = std::move(aligned);
  }

  if (!createIndex_ && e_prop_.size() == 1 &&
      e_prop_[0] == DataTypeId::kEmpty && src_vertex_bindings_.empty() &&
      dst_vertex_bindings_.empty() && prop_mappings_.size() == 2) {
    auto partitioned_source =
        std::dynamic_pointer_cast<InternalEdgeEndpointColumn>(
            ctx.get(prop_mappings_[0].first));
    auto partitioned_destination =
        std::dynamic_pointer_cast<InternalEdgeEndpointColumn>(
            ctx.get(prop_mappings_[1].first));
    if (partitioned_source && partitioned_destination &&
        partitioned_source->is_source() &&
        !partitioned_destination->is_source() &&
        partitioned_source->data() == partitioned_destination->data()) {
      TimerUnit lookup_timer;
      if (timer != nullptr) {
        lookup_timer.start();
      }
      static const std::vector<vid_t> kEmptyEndpoints;
      const auto* partition = partitioned_source->data()->find(
          src_label_id_, dst_label_id_);
      const auto& source_lids =
          partition == nullptr ? kEmptyEndpoints : partition->source_lids;
      const auto& destination_lids = partition == nullptr
                                         ? kEmptyEndpoints
                                         : partition->destination_lids;
      if (timer != nullptr) {
        auto stage = std::make_unique<OprTimer>();
        stage->set_name("FillInternalIdPartitionLookup");
        stage->add_num_tuples(source_lids.size());
        stage->record(lookup_timer);
        timer->add_child(std::move(stage));
      }

      auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph);
      if (ap_graph == nullptr) {
        RETURN_ERROR(Status(
            StatusCode::ERR_NOT_SUPPORTED,
            "Internal-ID edge batch insertion requires AP storage mode"));
      }
      size_t requested_worker_count = 1;
      auto thread_it = params.find(kInternalNumThreadsParam);
      if (thread_it != params.end()) {
        requested_worker_count = static_cast<size_t>(
            std::max<int32_t>(1, thread_it->second.GetValue<int32_t>()));
      }
      TimerUnit storage_timer;
      if (timer != nullptr) {
        storage_timer.start();
      }
      {
        ScopedFillWritebackCapture writeback(timer, !source_lids.empty());
        RETURN_STATUS_ERROR_IF_NOT_OK(ap_graph->BatchAddEdgesByInternalIds(
            src_label_id_, dst_label_id_, edge_label_id_, source_lids,
            destination_lids,
            partition == nullptr ? nullptr : &partition->edge_chunk_ends,
            partition == nullptr ? nullptr : &partition->out_degree_chunks,
            partition == nullptr ? nullptr : &partition->in_degree_chunks,
            requested_worker_count));
      }
      if (timer != nullptr) {
        auto stage = std::make_unique<OprTimer>();
        stage->set_name("FillEdgeStorageWrite");
        stage->add_num_tuples(source_lids.size());
        stage->record(storage_timer);
        timer->add_child(std::move(stage));
      }
      return neug::result<Context>(std::move(ctx));
    }

    auto source_column =
        std::dynamic_pointer_cast<IVertexColumn>(
            ctx.get(prop_mappings_[0].first));
    auto destination_column =
        std::dynamic_pointer_cast<IVertexColumn>(
            ctx.get(prop_mappings_[1].first));
    if (source_column && destination_column) {
      if (source_column->size() != destination_column->size()) {
        RETURN_ERROR(Status(
            StatusCode::ERR_INVALID_ARGUMENT,
            "Source and destination endpoint counts do not match"));
      }
      TimerUnit filter_timer;
      if (timer != nullptr) {
        filter_timer.start();
      }
      std::vector<vid_t> source_lids;
      std::vector<vid_t> destination_lids;
      source_lids.reserve(source_column->size());
      destination_lids.reserve(destination_column->size());
      for (size_t i = 0; i < source_column->size(); ++i) {
        if (!source_column->has_value(i) ||
            !destination_column->has_value(i)) {
          continue;
        }
        const auto source = source_column->get_vertex(i);
        const auto destination = destination_column->get_vertex(i);
        if (source.label_ == src_label_id_ &&
            destination.label_ == dst_label_id_) {
          source_lids.push_back(source.vid_);
          destination_lids.push_back(destination.vid_);
        }
      }
      if (timer != nullptr) {
        auto stage = std::make_unique<OprTimer>();
        stage->set_name("FillInternalIdFilter");
        stage->add_num_tuples(source_lids.size());
        stage->record(filter_timer);
        timer->add_child(std::move(stage));
      }

      auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph);
      if (ap_graph == nullptr) {
        RETURN_ERROR(Status(
            StatusCode::ERR_NOT_SUPPORTED,
            "Internal-ID edge batch insertion requires AP storage mode"));
      }
      TimerUnit storage_timer;
      if (timer != nullptr) {
        storage_timer.start();
      }
      size_t requested_worker_count = 1;
      auto thread_it = params.find(kInternalNumThreadsParam);
      if (thread_it != params.end()) {
        requested_worker_count = static_cast<size_t>(
            std::max<int32_t>(1, thread_it->second.GetValue<int32_t>()));
      }
      {
        ScopedFillWritebackCapture writeback(timer, !source_lids.empty());
        RETURN_STATUS_ERROR_IF_NOT_OK(ap_graph->BatchAddEdgesByInternalIds(
            src_label_id_, dst_label_id_, edge_label_id_, source_lids,
            destination_lids, nullptr, nullptr, nullptr,
            requested_worker_count));
      }
      if (timer != nullptr) {
        auto stage = std::make_unique<OprTimer>();
        stage->set_name("FillEdgeStorageWrite");
        stage->add_num_tuples(source_lids.size());
        stage->record(storage_timer);
        timer->add_child(std::move(stage));
      }
      return neug::result<Context>(std::move(ctx));
    }
  }

  TimerUnit materialize_timer;
  if (timer != nullptr) {
    materialize_timer.start();
  }
  // A FILL over a relationship group sends its complete source to each
  // physical child. Partition here, while ordinary bulk insertion retains
  // strict missing-endpoint errors and statement rollback.
  Context selected = ctx;
  if (is_fill && !createIndex_ && total_mappings.size() >= 2) {
    size_t variants = 0;
    for (const auto& [key, unused] : graph.schema().get_all_edge_schemas())
      if (std::get<2>(graph.schema().parse_edge_label(key)) == edge_label_id_)
        ++variants;
    if (variants > 1) {
      std::vector<size_t> rows;
      bool needs_filter = false;
      for (size_t row = 0; row < ctx.row_num(); ++row) {
        vid_t src, dst;
        const bool matches = graph.GetVertexIndex(
                src_label_id_,
                value_to_property(
                    ctx.get(total_mappings[0].first)->get_elem(row)),
                src) &&
            graph.GetVertexIndex(
                dst_label_id_,
                value_to_property(
                    ctx.get(total_mappings[1].first)->get_elem(row)),
                dst);
        if (!matches && !needs_filter) {
          needs_filter = true;
          rows.reserve(ctx.row_num());
          for (size_t kept = 0; kept < row; ++kept)
            rows.push_back(kept);
        } else if (matches && needs_filter) {
          rows.push_back(row);
        }
      }
      if (needs_filter)
        selected.reshuffle(rows);
    }
  }
  auto suppliers = create_record_batch_supplier(selected, total_mappings);
  if (timer != nullptr) {
    auto stage = std::make_unique<OprTimer>();
    stage->set_name("FillRecordBatchMaterialize");
    stage->add_num_tuples(ctx.row_num());
    stage->record(materialize_timer);
    timer->add_child(std::move(stage));
  }

  TimerUnit storage_timer;
  if (timer != nullptr) {
    storage_timer.start();
  }
  for (auto& supplier : suppliers) {
    if (createIndex_) {
      std::vector<std::string> property_names;
      if (prop_mappings_.size() > 2) {
        property_names.reserve(prop_mappings_.size() - 2);
        for (size_t i = 2; i < prop_mappings_.size(); ++i) {
          property_names.emplace_back(prop_mappings_[i].second);
        }
      }
      {
        ScopedFillWritebackCapture writeback(timer, selected.row_num() > 0);
        RETURN_STATUS_ERROR_IF_NOT_OK(graph.SetEdgeProperties(
            src_label_id_, dst_label_id_, edge_label_id_,
            std::move(property_names), supplier));
      }
    } else {
      const char* fresh_fill = std::getenv("NEUG_BENCHMARK_FAST_FRESH_REL_FILL");
      if (is_fill && fresh_fill && std::string_view(fresh_fill) == "1") {
        auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph);
        if (!ap_graph)
          RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                              "Fresh FILL bulk write requires AP storage mode"));
        {
          ScopedFillWritebackCapture writeback(timer, selected.row_num() > 0);
          RETURN_STATUS_ERROR_IF_NOT_OK(ap_graph->BatchAddEdgesFreshFill(
              src_label_id_, dst_label_id_, edge_label_id_, supplier));
        }
      } else {
        {
          ScopedFillWritebackCapture writeback(timer, selected.row_num() > 0);
          RETURN_STATUS_ERROR_IF_NOT_OK(graph.BatchAddEdges(
              src_label_id_, dst_label_id_, edge_label_id_, supplier));
        }
      }
    }
  }
  if (timer != nullptr) {
    auto stage = std::make_unique<OprTimer>();
    stage->set_name(createIndex_ ? "FillEdgePropertyStorageWrite"
                                 : "FillEdgeStorageWrite");
    stage->add_num_tuples(ctx.row_num());
    stage->record(storage_timer);
    timer->add_child(std::move(stage));
  }
  return neug::result<Context>(std::move(ctx));
}

bool get_edge_triplet_label_ids(const Schema& schema,
                                const physical::EdgeType& edge_type,
                                label_t& edge_label, label_t& src_type,
                                label_t& dst_type) {
  switch (edge_type.type_name().item_case()) {
  case ::common::NameOrId::kId: {
    edge_label = edge_type.type_name().id();
    break;
  }
  case ::common::NameOrId::kName: {
    edge_label = schema.get_edge_label_id(edge_type.type_name().name());
    break;
  }
  default:
    LOG(ERROR) << "Unknown edge type: " << edge_type.type_name().DebugString();
    return false;
  }
  switch (edge_type.src_type_name().item_case()) {
  case ::common::NameOrId::kId: {
    src_type = edge_type.src_type_name().id();
    break;
  }
  case ::common::NameOrId::kName: {
    src_type = schema.get_vertex_label_id(edge_type.src_type_name().name());
    break;
  }
  default:
    LOG(ERROR) << "Unknown edge type: " << edge_type.type_name().DebugString();
    return false;
  }
  switch (edge_type.dst_type_name().item_case()) {
  case ::common::NameOrId::kId: {
    dst_type = edge_type.dst_type_name().id();
    break;
  }
  case ::common::NameOrId::kName: {
    dst_type = schema.get_vertex_label_id(edge_type.dst_type_name().name());
    break;
  }
  default:
    LOG(ERROR) << "Unknown edge type: " << edge_type.type_name().DebugString();
    return false;
  }
  return true;
}

neug::result<OpBuildResultT> BatchInsertEdgeOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta ret_meta = ctx_meta;
  const auto& opr = plan.plan(op_idx).opr().load_edge();
  // before BatchInsertEdgeOpr, we assume the raw data has already been loaded
  // into memory, with each tag points to a column.

  if (!opr.has_edge_type()) {
    LOG(FATAL) << "BatchInsertEdgeOprBuilder::Build: edge type is not set";
  }
  label_t edge_type, src_type, dst_type;
  get_edge_triplet_label_ids(schema, opr.edge_type(), edge_type, src_type,
                             dst_type);

  // parse property mappings
  std::vector<std::pair<int32_t, std::string>> prop_mappings,
      src_vertex_bindings, dst_vertex_binds;
  parse_property_mappings(opr.property_mappings(), prop_mappings);
  parse_property_mappings(opr.source_vertex_binding(), src_vertex_bindings);
  parse_property_mappings(opr.destination_vertex_binding(), dst_vertex_binds);

  std::vector<DataTypeId> edge_prop_types;
  auto edge_props =
      schema.get_edge_properties_id(src_type, dst_type, edge_type);
  if (edge_props.empty()) {
    edge_prop_types.emplace_back(DataTypeId::kEmpty);
  } else {
    for (const auto& prop : edge_props) {
      edge_prop_types.emplace_back(prop);
    }
  }
  auto createIndex = opr.is_create_index();
  std::vector<std::pair<std::string, DataType>> internal_properties;
  // Both property fills and derived-edge insertion carry internal aggregate
  // states. The latter intentionally has is_create_index() == false.
  for (size_t i = 2; i < prop_mappings.size(); ++i) {
    const auto& [alias, property_name] = prop_mappings[i];
    if (property_name.starts_with(
            common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) {
      internal_properties.emplace_back(property_name, ctx_meta.get(alias));
    }
  }
  return std::make_pair(
      std::make_unique<BatchInsertEdgeOpr>(
          edge_type, src_type, dst_type, edge_prop_types, prop_mappings,
          src_vertex_bindings, dst_vertex_binds,
          std::move(internal_properties), schema.get_vertex_label_name(src_type),
          schema.get_vertex_label_name(dst_type),
          schema.get_edge_label_name(edge_type), createIndex),
      ret_meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
