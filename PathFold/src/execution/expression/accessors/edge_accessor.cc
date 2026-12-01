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

#include "neug/execution/expression/accessors/edge_accessor.h"

namespace neug {
namespace execution {

thread_local const std::vector<LabelTriplet>* ScopedEdgeBindingLabels::current_ = nullptr;

class BindedEdgePropertyAccessor : public EdgeExprBase {
 public:
  BindedEdgePropertyAccessor(const StorageReadInterface& graph,
                             const std::string& prop_name, const DataType& type)
      : type_(type) {
    const auto bind_label = [&](const LabelTriplet& label) {
      const auto names = graph.schema().get_edge_property_names(
          label.src_label, label.dst_label, label.edge_label);
      for (size_t i = 0; i < names.size(); ++i) {
        if (names[i] == prop_name) {
          edge_accessors_[label] = graph.GetEdgeDataAccessor(
              label.src_label, label.dst_label, label.edge_label, i);
          break;
        }
      }
    };
    if (const auto* labels = ScopedEdgeBindingLabels::current()) {
      for (const auto& label : *labels) {
        if (label.src_label < graph.schema().vertex_label_frontier() &&
            label.dst_label < graph.schema().vertex_label_frontier() &&
            label.edge_label < graph.schema().edge_label_frontier() &&
            graph.schema().vertex_label_valid(label.src_label) &&
            graph.schema().vertex_label_valid(label.dst_label) &&
            graph.schema().exist(label.src_label, label.dst_label, label.edge_label))
          bind_label(label);
      }
      return;
    }
    for (const auto& [src_label, dst_label, edge_label, column] :
         graph.schema().find_edge_property(prop_name)) {
      edge_accessors_[LabelTriplet{src_label, dst_label, edge_label}] =
          graph.GetEdgeDataAccessor(src_label, dst_label, edge_label, column);
    }
  }

  Value eval_edge(const LabelTriplet& label, vid_t src, vid_t dst,
                  const void* data_ptr) const override {
    auto it = edge_accessors_.find(label);
    if (it == edge_accessors_.end()) {
      return Value(type_);  // return null value
    }
    const auto& accessor = it->second;
    auto prop = accessor.get_data_from_ptr(data_ptr);
    return property_to_value(prop);
  }

  const DataType& type() const override { return type_; }

 private:
  DataType type_;
  std::map<LabelTriplet, EdgeDataAccessor> edge_accessors_;
};

class BindedEdgeLabelAccessor : public EdgeExprBase {
 public:
  explicit BindedEdgeLabelAccessor(const IStorageInterface& graph)
      : schema_(graph.schema()) {
    type_ = DataType(DataTypeId::kVarchar);
  }

  std::string typed_eval_edge(const LabelTriplet& label, vid_t, vid_t,
                              const void*) const {
    return schema_.get_edge_label_name(label.edge_label);
  }

  Value eval_edge(const LabelTriplet& label, vid_t src, vid_t dst,
                  const void* data_ptr) const override {
    return Value::STRING(schema_.get_edge_label_name(label.edge_label));
  }
  const DataType& type() const override { return type_; }

 private:
  DataType type_;
  const Schema& schema_;
};

std::unique_ptr<BindedExprBase> EdgeAccessor::bind(
    const IStorageInterface* storage, const ParamsMap& params) const {
  switch (access_type_) {
  case GraphAccessType::kProperty: {
    auto storage_read = dynamic_cast<const StorageReadInterface*>(storage);
    return std::make_unique<BindedEdgePropertyAccessor>(*storage_read,
                                                        property_name_, type_);
  }
  case GraphAccessType::kLabel: {
    return std::make_unique<BindedEdgeLabelAccessor>(*storage);
  }
  default:
    LOG(FATAL) << "Unknown GraphAccessorType: "
               << static_cast<int>(access_type_);
    break;
  }
  return nullptr;
}
}  // namespace execution
}  // namespace neug
