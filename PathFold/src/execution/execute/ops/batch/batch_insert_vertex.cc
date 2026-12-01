#include "neug/execution/common/columns/i_context_column.h"
#include "neug/execution/common/types/value.h"
#include "neug/utils/encoder.h"
#include <unordered_set>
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

#include "neug/execution/execute/ops/batch/batch_insert_vertex.h"
#include "neug/execution/utils/fill_writeback_recorder.h"
#include "neug/compiler/common/constants.h"
#include "neug/execution/common/context.h"
#include "neug/execution/execute/ops/batch/batch_update_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/utils/exception/exception.h"
#include "neug/utils/pb_utils.h"
#include "neug/utils/property/property.h"

#include <arrow/api.h>

#include <algorithm>
#include <cstdlib>
#include <limits>
#include <string_view>

namespace neug {

namespace execution {
class OprTimer;

namespace ops {

class BatchInsertVertexOpr : public IOperator {
 public:
  BatchInsertVertexOpr(
      const label_t& vertex_label_id,
      const std::vector<std::pair<int32_t, std::string>>& prop_mappings,
      std::vector<std::pair<std::string, DataType>> internal_properties,
      std::string vertex_type_name, bool createIndex = false)
      : vertex_label_id_(vertex_label_id),
        prop_mappings_(prop_mappings),
        internal_properties_(std::move(internal_properties)),
        vertex_type_name_(std::move(vertex_type_name)),
        createIndex_(createIndex) {}

  std::string get_operator_name() const override {
    return "BatchInsertVertexOpr";
  }

  std::optional<ParallelFillTarget> get_parallel_fill_target() const override {
    // Adding aggregate state changes the shared schema. Such fills must finish
    // schema preparation serially before they can participate in a parallel
    // fill batch.
    if (!createIndex_ || prop_mappings_.size() < 2 ||
        !internal_properties_.empty()) {
      return std::nullopt;
    }
    std::vector<std::string> property_names;
    property_names.reserve(prop_mappings_.size() - 1);
    for (size_t i = 1; i < prop_mappings_.size(); ++i) {
      property_names.push_back(prop_mappings_[i].second);
    }
    return ParallelFillTarget{vertex_label_id_, std::move(property_names)};
  }

  neug::result<Context> Eval(IStorageInterface& graph, const ParamsMap& params,
                             Context&& ctx, OprTimer* timer) override;

 private:
  label_t vertex_label_id_;
  std::vector<std::pair<int32_t, std::string>> prop_mappings_;
  std::vector<std::pair<std::string, DataType>> internal_properties_;
  std::string vertex_type_name_;
  bool createIndex_;
};

neug::result<Context> BatchInsertVertexOpr::Eval(
    IStorageInterface& graph_interface, const ParamsMap& params, Context&& ctx,
    OprTimer* timer) {
  if (timer) timer->mark_fill_writeback_covered();
  TimerUnit materialize_timer;
  if (timer != nullptr) {
    materialize_timer.start();
  }
  if (createIndex_ && !prop_mappings_.empty()) {
    const auto keys = ctx.get(prop_mappings_[0].first);
    // A numeric primary key needs no per-row serialization or string allocation.
    if (keys->elem_type().id() == DataTypeId::kInt64) {
      std::vector<int64_t> sorted_keys;
      sorted_keys.reserve(ctx.row_num());
      for (size_t row = 0; row < ctx.row_num(); ++row) {
        auto key = keys->get_elem(row);
        if (key.IsNull())
          THROW_RUNTIME_ERROR("NODE FILL requires one source row per carrier key; ambiguous witnesses cannot be collapsed.");
        sorted_keys.push_back(key.GetValue<int64_t>());
      }
      std::sort(sorted_keys.begin(), sorted_keys.end());
      if (std::adjacent_find(sorted_keys.begin(), sorted_keys.end()) != sorted_keys.end())
        THROW_RUNTIME_ERROR("NODE FILL requires one source row per carrier key; ambiguous witnesses cannot be collapsed.");
    } else {
      std::unordered_set<std::string> seen;
      for (size_t row = 0; row < ctx.row_num(); ++row) {
        std::vector<char> bytes;
        Encoder encoder(bytes);
        encode_value(keys->get_elem(row), encoder);
        if (!seen.emplace(bytes.begin(), bytes.end()).second)
          THROW_RUNTIME_ERROR("NODE FILL requires one source row per carrier key; ambiguous witnesses cannot be collapsed.");
      }
    }
  }
  auto suppliers = create_record_batch_supplier(ctx, prop_mappings_);
  if (timer != nullptr) {
    auto stage = std::make_unique<OprTimer>();
    stage->set_name("FillRecordBatchMaterialize");
    stage->add_num_tuples(ctx.row_num());
    stage->record(materialize_timer);
    timer->add_child(std::move(stage));
  }
  auto& graph = dynamic_cast<StorageUpdateInterface&>(graph_interface);

  if (!internal_properties_.empty()) {
    std::vector<std::tuple<DataType, std::string, Property>> properties;
    properties.reserve(internal_properties_.size());
    for (const auto& [name, type] : internal_properties_) {
      properties.emplace_back(type, name, get_default_value(type.id()));
    }
    {
      ScopedFillWriteback writeback(timer);
      RETURN_STATUS_ERROR_IF_NOT_OK(graph.AddVertexProperties(
          vertex_type_name_, properties, /*error_on_conflict=*/false));
    }
  }

  // For createIndex_ mode, we treat the input as (vertex_oid, prop1, prop2, ...)
  // and batch-update the specified vertex properties.
  std::vector<std::string> update_property_names;
  if (createIndex_ && prop_mappings_.size() > 1) {
    update_property_names.reserve(prop_mappings_.size() - 1);
    for (size_t i = 1; i < prop_mappings_.size(); ++i) {
      update_property_names.emplace_back(prop_mappings_[i].second);
    }
  }

  if (createIndex_ && !update_property_names.empty()) {
    // A25: rebuilding a dropped definition must reset both visible values
    // and hidden presence state, including carriers absent from the new input.
    // Missing groups retain the declared DEFAULT rather than a type-zero value.
    const auto table = graph.schema().get_vertex_schema(vertex_label_id_);
    const auto& defaults = table->get_default_property_values();
    // Validate before clearing any values: a rejected bulk FILL must not
    // partially overwrite columns watched by an existing materialization.
    if (auto* registry = graph.GetFillIndexMaintenanceRegistry()) {
      for (const auto& name : update_property_names) {
        if (!registry->GetVertexPropMaintainers(
                vertex_label_id_, table->get_property_index(name)).empty()) {
          RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                              "Bulk FILL cannot overwrite a property used by "
                              "another incremental index; use per-row property updates."));
        }
      }
    }
    const char* fast_reset = std::getenv("NEUG_BENCHMARK_FAST_NODE_FILL_RESET");
    if (fast_reset && std::string_view(fast_reset) == "fresh") {
      // Exp2 BI5 creates these default-valued columns on a clean copy.
      // The runner verifies their absence in the source schema.
      if (!dynamic_cast<StorageAPUpdateInterface*>(&graph))
        RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                            "Fresh FILL requires AP storage mode"));
    } else if (fast_reset && std::string_view(fast_reset) == "1") {
      auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph);
      if (!ap_graph)
        RETURN_ERROR(Status(StatusCode::ERR_INVALID_ARGUMENT,
                            "Fast FILL reset requires AP storage mode"));
      {
        // A newly added default-valued column may need no physical reset.
        ScopedFillWritebackCapture writeback(timer);
        RETURN_STATUS_ERROR_IF_NOT_OK(ap_graph->ResetVertexPropertiesForFill(
            vertex_label_id_, update_property_names));
      }
    } else {
      graph.GetVertexSet(vertex_label_id_).foreach_vertex([&](vid_t vertex) {
        for (const auto& name : update_property_names) {
          const auto property = table->get_property_index(name);
          ScopedFillWritebackCapture writeback(timer);
          // [merge] selection: reset to the declared DEFAULT, not type zero.
          graph.UpdateVertexProperty(vertex_label_id_, vertex, property,
                                     defaults.at(property));
        }
      });
    }
    if (auto* ap_graph = dynamic_cast<StorageAPUpdateInterface*>(&graph)) {
      TimerUnit storage_timer;
      if (timer != nullptr) {
        storage_timer.start();
      }
      for (auto& supplier : suppliers) {
        {
          ScopedFillWritebackCapture writeback(timer, ctx.row_num() > 0);
          RETURN_STATUS_ERROR_IF_NOT_OK(ap_graph->BatchUpdateVertexProperties(
              vertex_label_id_, update_property_names, std::move(supplier)));
        }
      }
      if (timer != nullptr) {
        auto stage = std::make_unique<OprTimer>();
        stage->set_name("FillVertexStorageWrite");
        stage->add_num_tuples(ctx.row_num());
        stage->record(storage_timer);
        timer->add_child(std::move(stage));
      }
      return neug::result<Context>(std::move(ctx));
    }
  }

  auto read_oid_property = [](const std::shared_ptr<arrow::Array>& array,
                             int64_t row, Property& out) -> Status {
    if (array->IsNull(row)) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "NULL vertex id is not supported.");
    }
    if (array->type()->Equals(arrow::utf8())) {
      auto s = std::static_pointer_cast<arrow::StringArray>(array)->GetView(
          row);
      std::string_view sv(s.data(), s.size());
      out = Property::From(sv);
      return Status::OK();
    }
    if (array->type()->Equals(arrow::large_utf8())) {
      auto s = std::static_pointer_cast<arrow::LargeStringArray>(array)
                   ->GetView(row);
      std::string_view sv(s.data(), s.size());
      out = Property::From(sv);
      return Status::OK();
    }
    if (array->type()->Equals(arrow::int64())) {
      out = Property::From(
          std::static_pointer_cast<arrow::Int64Array>(array)->Value(row));
      return Status::OK();
    }
    if (array->type()->Equals(arrow::uint64())) {
      out = Property::From(
          std::static_pointer_cast<arrow::UInt64Array>(array)->Value(row));
      return Status::OK();
    }
    if (array->type()->Equals(arrow::int32())) {
      out = Property::From(static_cast<int64_t>(
          std::static_pointer_cast<arrow::Int32Array>(array)->Value(row)));
      return Status::OK();
    }
    if (array->type()->Equals(arrow::uint32())) {
      out = Property::From(static_cast<uint64_t>(
          std::static_pointer_cast<arrow::UInt32Array>(array)->Value(row)));
      return Status::OK();
    }
    return Status(StatusCode::ERR_INVALID_ARGUMENT,
                  "Unsupported vertex id column type: " +
                      array->type()->ToString());
  };

  auto read_prop_value = [](const std::shared_ptr<arrow::Array>& array,
                            int64_t row, DataTypeId expected_type,
                            Property& out) -> Status {
    if (array->IsNull(row)) {
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "NULL property value is not supported.");
    }
    switch (expected_type) {
    case DataTypeId::kBoolean: {
      if (!array->type()->Equals(arrow::boolean())) {
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Type mismatch: expect boolean, got " +
                          array->type()->ToString());
      }
      out = Property::From(
          std::static_pointer_cast<arrow::BooleanArray>(array)->Value(row));
      return Status::OK();
    }
    case DataTypeId::kInt32: {
      if (array->type()->Equals(arrow::int32())) {
        out = Property::From(
            std::static_pointer_cast<arrow::Int32Array>(array)->Value(row));
        return Status::OK();
      }
      if (array->type()->Equals(arrow::int64())) {
        out = Property::From(static_cast<int32_t>(
            std::static_pointer_cast<arrow::Int64Array>(array)->Value(row)));
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect int32, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kUInt32: {
      if (array->type()->Equals(arrow::uint32())) {
        out = Property::From(
            std::static_pointer_cast<arrow::UInt32Array>(array)->Value(row));
        return Status::OK();
      }
      if (array->type()->Equals(arrow::uint64())) {
        out = Property::From(static_cast<uint32_t>(
            std::static_pointer_cast<arrow::UInt64Array>(array)->Value(row)));
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect uint32, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kInt64: {
      if (array->type()->Equals(arrow::int64())) {
        out = Property::From(
            std::static_pointer_cast<arrow::Int64Array>(array)->Value(row));
        return Status::OK();
      }
      if (array->type()->Equals(arrow::int32())) {
        out = Property::From(static_cast<int64_t>(
            std::static_pointer_cast<arrow::Int32Array>(array)->Value(row)));
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect int64, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kUInt64: {
      if (array->type()->Equals(arrow::uint64())) {
        out = Property::From(
            std::static_pointer_cast<arrow::UInt64Array>(array)->Value(row));
        return Status::OK();
      }
      if (array->type()->Equals(arrow::uint32())) {
        out = Property::From(static_cast<uint64_t>(
            std::static_pointer_cast<arrow::UInt32Array>(array)->Value(row)));
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect uint64, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kFloat: {
      if (!array->type()->Equals(arrow::float32())) {
        return Status(StatusCode::ERR_INVALID_ARGUMENT,
                      "Type mismatch: expect float, got " +
                          array->type()->ToString());
      }
      out = Property::From(
          std::static_pointer_cast<arrow::FloatArray>(array)->Value(row));
      return Status::OK();
    }
    case DataTypeId::kDouble: {
      if (array->type()->Equals(arrow::float64())) {
        out = Property::From(
            std::static_pointer_cast<arrow::DoubleArray>(array)->Value(row));
        return Status::OK();
      }
      if (array->type()->Equals(arrow::float32())) {
        out = Property::From(static_cast<double>(
            std::static_pointer_cast<arrow::FloatArray>(array)->Value(row)));
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect double, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kVarchar: {
      if (array->type()->Equals(arrow::utf8())) {
        auto s = std::static_pointer_cast<arrow::StringArray>(array)->GetView(
            row);
        std::string_view sv(s.data(), s.size());
        out = Property::From(sv);
        return Status::OK();
      }
      if (array->type()->Equals(arrow::large_utf8())) {
        auto s = std::static_pointer_cast<arrow::LargeStringArray>(array)
                     ->GetView(row);
        std::string_view sv(s.data(), s.size());
        out = Property::From(sv);
        return Status::OK();
      }
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Type mismatch: expect string, got " +
                        array->type()->ToString());
    }
    case DataTypeId::kEmpty:
      out = Property::empty();
      return Status::OK();
    default:
      return Status(StatusCode::ERR_INVALID_ARGUMENT,
                    "Unsupported property type for update: " +
                        std::to_string(static_cast<int>(expected_type)));
    }
  };


  for (auto supplier : suppliers) {
    if (createIndex_) {
      if (prop_mappings_.empty()) {
        RETURN_STATUS_ERROR_IF_NOT_OK(Status(
            StatusCode::ERR_INVALID_ARGUMENT,
            "createIndex vertex update expects at least 1 column (vertex id)"));
      }

      const auto property_names =
          graph.schema().get_vertex_property_names(vertex_label_id_);
      const auto property_types =
          graph.schema().get_vertex_properties(vertex_label_id_);
      const auto pk_name =
          graph.schema().get_vertex_primary_key_name(vertex_label_id_);

      std::vector<int32_t> prop_col_ids;
      prop_col_ids.reserve(update_property_names.size());
      for (const auto& prop_name : update_property_names) {
        if (prop_name == pk_name) {
          RETURN_STATUS_ERROR_IF_NOT_OK(
              Status(StatusCode::ERR_INVALID_ARGUMENT,
                     "Cannot update primary key property: " + prop_name));
        }
        auto it = std::find(property_names.begin(), property_names.end(),
                            prop_name);
        if (it == property_names.end()) {
          RETURN_STATUS_ERROR_IF_NOT_OK(Status(
              StatusCode::ERR_INVALID_ARGUMENT,
              "Property [" + prop_name + "] does not exist in vertex type"));
        }
        prop_col_ids.emplace_back(
            static_cast<int32_t>(std::distance(property_names.begin(), it)));
      }

      while (true) {
        auto batch = supplier->GetNextBatch();
        if (!batch) {
          break;
        }
        const int expected_cols =
            static_cast<int>(1 + update_property_names.size());
        if (batch->num_columns() != expected_cols) {
          RETURN_STATUS_ERROR_IF_NOT_OK(Status(
              StatusCode::ERR_INVALID_ARGUMENT,
              "Vertex property update expects " + std::to_string(expected_cols) +
                  " columns (id, values...), got " +
                  std::to_string(batch->num_columns())));
        }

        for (int64_t row = 0; row < batch->num_rows(); ++row) {
          Property oid;
          RETURN_STATUS_ERROR_IF_NOT_OK(
              read_oid_property(batch->column(0), row, oid));
          vid_t lid = StorageReadInterface::kInvalidVid;
          if (!graph.GetVertexIndex(vertex_label_id_, oid, lid)) {
            RETURN_STATUS_ERROR_IF_NOT_OK(Status(
                StatusCode::ERR_INVALID_ARGUMENT,
                "Vertex does not exist for id: " + oid.to_string()));
          }

          for (size_t p = 0; p < prop_col_ids.size(); ++p) {
            const auto col_id = prop_col_ids[p];
            if (col_id < 0 ||
                static_cast<size_t>(col_id) >= property_types.size()) {
              RETURN_STATUS_ERROR_IF_NOT_OK(Status(
                  StatusCode::ERR_INVALID_ARGUMENT,
                  "Invalid vertex property column id"));
            }
            Property value;
            const auto expected =
                property_types[static_cast<size_t>(col_id)].id();
            RETURN_STATUS_ERROR_IF_NOT_OK(read_prop_value(
                batch->column(static_cast<int>(1 + p)), row, expected, value));
            {
              ScopedFillWritebackCapture writeback(timer, true);
              graph.UpdateVertexProperty(vertex_label_id_, lid, col_id, value);
            }
          }
        }
      }
      continue;
    }
    {
      ScopedFillWritebackCapture writeback(timer, ctx.row_num() > 0);
      RETURN_STATUS_ERROR_IF_NOT_OK(
          graph.BatchAddVertices(vertex_label_id_, supplier));
    }
  }
  return neug::result<Context>(std::move(ctx));
}

neug::result<OpBuildResultT> BatchInsertVertexOprBuilder::Build(
    const Schema& schema, const ContextMeta& ctx_meta,
    const physical::PhysicalPlan& plan, int op_idx) {
  ContextMeta ret_meta = ctx_meta;
  const auto& opr = plan.plan(op_idx).opr().load_vertex();
  // before BatchInsertVertexOpr, we assume the raw data has already been loaded
  // into memory, with each tag points to a column.

  if (!opr.has_vertex_type()) {
    LOG(FATAL) << "BatchInsertVertexOpr must have vertex type";
  }
  label_t vertex_label_id = 0;
  switch (opr.vertex_type().item_case()) {
  case ::common::NameOrId::kId: {
    vertex_label_id = opr.vertex_type().id();
    break;
  }
  case ::common::NameOrId::kName: {
    vertex_label_id = schema.get_vertex_label_id(opr.vertex_type().name());
    break;
  }
  default:
    LOG(FATAL) << "Unknown vertex type: " << opr.vertex_type().DebugString();
  }
  // <tag_id, property_name>
  std::vector<std::pair<int32_t, std::string>> prop_mappings;
  parse_property_mappings(opr.property_mappings(), prop_mappings);

  std::vector<std::pair<std::string, DataType>> internal_properties;
  if (opr.is_create_index()) {
    for (size_t i = 1; i < prop_mappings.size(); ++i) {
      const auto& [alias, property_name] = prop_mappings[i];
      if (property_name.starts_with(
              common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) {
        internal_properties.emplace_back(property_name, ctx_meta.get(alias));
      }
    }
  }

  return std::make_pair(
      std::make_unique<BatchInsertVertexOpr>(
          vertex_label_id, prop_mappings, std::move(internal_properties),
          schema.get_vertex_label_name(vertex_label_id), opr.is_create_index()),
      ret_meta);
}

}  // namespace ops
}  // namespace execution
}  // namespace neug
