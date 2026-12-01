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
#include <vector>
#include "neug/execution/expression/accessors/common.h"
#include "neug/execution/expression/expr.h"

namespace neug {
namespace execution {

// Restrict only the synchronous binding of expressions evaluated on a known
// edge domain. Accessors capture their own immutable lookup tables; traversal
// workers never consult this thread-local scope. Nested binds restore it.
class ScopedEdgeBindingLabels {
 public:
  explicit ScopedEdgeBindingLabels(const std::vector<LabelTriplet>& labels)
      : previous_(current_) { current_ = &labels; }
  ~ScopedEdgeBindingLabels() { current_ = previous_; }
  ScopedEdgeBindingLabels(const ScopedEdgeBindingLabels&) = delete;
  ScopedEdgeBindingLabels& operator=(const ScopedEdgeBindingLabels&) = delete;
  static const std::vector<LabelTriplet>* current() { return current_; }
 private:
  const std::vector<LabelTriplet>* previous_;
  static thread_local const std::vector<LabelTriplet>* current_;
};

class EdgeAccessor : public ExprBase {
 public:
  EdgeAccessor(const DataType& type, GraphAccessType access_type,
               const std::string& property_name)
      : type_(type), access_type_(access_type), property_name_(property_name) {}

  const DataType& type() const override { return type_; }

  static std::unique_ptr<ExprBase> create_property_accessor(
      const DataType& type, const std::string& property_name) {
    return std::make_unique<EdgeAccessor>(type, GraphAccessType::kProperty,
                                          property_name);
  }

  static std::unique_ptr<ExprBase> create_label_accessor() {
    return std::make_unique<EdgeAccessor>(DataType(DataTypeId::kVarchar),
                                          GraphAccessType::kLabel, "");
  }

  std::unique_ptr<BindedExprBase> bind(const IStorageInterface* storage,
                                       const ParamsMap& params) const override;

  std::string name() const override {
    switch (access_type_) {
    case GraphAccessType::kLabel:
      return "EdgeLabelAccessor";
    case GraphAccessType::kProperty:
      return std::string("EdgePropertyAccessor[") + property_name_ + "]";
    default:
      return "UnknownEdgeAccessor";
    }
  }

 private:
  DataType type_;
  GraphAccessType access_type_;
  std::string property_name_;
};
}  // namespace execution
}  // namespace neug
