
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

#include <functional>
#include <optional>

#include "neug/execution/common/types/value.h"
#include "neug/execution/utils/pb_parse_utils.h"

#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/utils/exception/exception.h"
#include "neug/utils/property/types.h"

namespace common {
class Expression;
}

namespace neug {

namespace execution {

bool is_pk_oid_exact_check(const neug::Schema& schema, label_t label,
                           const common::Expression& expr);

enum class SPPredicateType {
  kPropertyGT,
  kPropertyLT,
  kPropertyLE,
  kPropertyGE,
  kPropertyEQ,
  kPropertyNE,
  kPropertyBetween,
  kWithIn,
  kUnknown
};

SPPredicateType parse_sp_pred(const common::Expression& expr);

template <typename T>
class SLEdgePropertyGetter {
 public:
  SLEdgePropertyGetter(const StorageReadInterface& graph,
                       const std::vector<LabelTriplet>& labels,
                       const std::string& property_name) {
    CHECK_EQ(labels.size(), 1);
    int prop_id = 0;
    for (auto& name : graph.schema().get_edge_property_names(
             labels[0].src_label, labels[0].dst_label, labels[0].edge_label)) {
      if (name == property_name) {
        break;
      }
      ++prop_id;
    }
    ed_accessor_ =
        graph.GetEdgeDataAccessor(labels[0].src_label, labels[0].dst_label,
                                  labels[0].edge_label, prop_id);
  }
  ~SLEdgePropertyGetter() = default;

  inline T get(label_t v_label, vid_t v, label_t nbr_label, vid_t nbr,
               label_t edge_label, Direction dir, const void* data_ptr) const {
    return ed_accessor_.get_typed_data_from_ptr<T>(data_ptr);
  }

 private:
  EdgeDataAccessor ed_accessor_;
};

template <typename T>
class MLEdgePropertyGetter {
 public:
  MLEdgePropertyGetter(const IStorageInterface& gi,
                       const std::vector<LabelTriplet>& labels,
                       const std::string& property_name) {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(gi);
    // property_name -> prop_id
    for (const auto& lt : labels) {
      int prop_id = 0;
      for (auto& name : graph.schema().get_edge_property_names(
               lt.src_label, lt.dst_label, lt.edge_label)) {
        if (name == property_name) {
          break;
        }
        ++prop_id;
      }
      ed_accessors_.emplace(
          lt, graph.GetEdgeDataAccessor(lt.src_label, lt.dst_label,
                                        lt.edge_label, prop_id));
    }
  }
  ~MLEdgePropertyGetter() = default;

  inline T get(label_t v_label, vid_t v, label_t nbr_label, vid_t nbr,
               label_t edge_label, Direction dir, const void* data_ptr) const {
    auto label_triplet = (dir == Direction::kOut)
                             ? LabelTriplet{v_label, nbr_label, edge_label}
                             : LabelTriplet{nbr_label, v_label, edge_label};
    return ed_accessors_.at(label_triplet)
        .template get_typed_data_from_ptr<T>(data_ptr);
  }

 private:
  std::map<LabelTriplet, EdgeDataAccessor> ed_accessors_;
};

template <typename T>
class SLVertexPropertyGetter {
 public:
  SLVertexPropertyGetter(const IStorageInterface& graph, label_t label,
                         const std::string& property_name) {
    column_ =
        std::dynamic_pointer_cast<StorageReadInterface::vertex_column_t<T>>(
            dynamic_cast<const StorageReadInterface&>(graph)
                .GetVertexPropColumn(label, property_name));
  }
  ~SLVertexPropertyGetter() = default;

  inline T get(label_t label, vid_t v) const { return column_->get_view(v); }

 private:
  std::shared_ptr<StorageReadInterface::vertex_column_t<T>> column_;
};

template <typename T>
class MLVertexPropertyGetter {
 public:
  MLVertexPropertyGetter(const IStorageInterface& gi,
                         const std::string& property_name) {
    const auto& graph = dynamic_cast<const StorageReadInterface&>(gi);
    columns_.resize(graph.schema().vertex_label_frontier());
    for (label_t i = 0; i < graph.schema().vertex_label_frontier(); ++i) {
      if (!graph.schema().vertex_label_valid(i)) {
        continue;
      }
      columns_[i] =
          std::dynamic_pointer_cast<StorageReadInterface::vertex_column_t<T>>(
              graph.GetVertexPropColumn(i, property_name));
    }
  }
  ~MLVertexPropertyGetter() = default;

  inline T get(label_t label, vid_t v) const {
    return columns_[label]->get_view(v);
  }

 private:
  std::vector<std::shared_ptr<StorageReadInterface::vertex_column_t<T>>>
      columns_;
};

template <typename T>
class GTCmp {
 public:
  using data_t = T;

  GTCmp() = default;
  explicit GTCmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return target_ < v; }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class LTCmp {
 public:
  using data_t = T;

  LTCmp() = default;
  explicit LTCmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return v < target_; }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class EQCmp {
 public:
  using data_t = T;

  EQCmp() = default;
  explicit EQCmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return target_ == v; }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class GECmp {
 public:
  using data_t = T;

  GECmp() = default;
  explicit GECmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return !(v < target_); }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class LECmp {
 public:
  using data_t = T;

  LECmp() = default;
  explicit LECmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return !(target_ < v); }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class NECmp {
 public:
  using data_t = T;

  NECmp() = default;
  explicit NECmp(const T& target) : target_(target) {}
  bool operator()(const T& v) const { return !(target_ == v); }

  void reset(const std::vector<T>& targets) { target_ = targets[0]; }

 private:
  T target_;
};

template <typename T>
class BetweenCmp {
 public:
  using data_t = T;

  BetweenCmp() = default;
  BetweenCmp(const T& from, const T& to, bool lower_inclusive = true,
             bool upper_inclusive = false)
      : from_(from), to_(to), lower_inclusive_(lower_inclusive),
        upper_inclusive_(upper_inclusive) {}

  bool operator()(const T& v) const {
    return (lower_inclusive_ ? !(v < from_) : from_ < v) &&
           (upper_inclusive_ ? !(to_ < v) : v < to_);
  }

  void reset(const std::vector<T>& targets) {
    from_ = targets[0];
    to_ = targets[1];
  }

 private:
  T from_;
  T to_;
  bool lower_inclusive_ = true;
  bool upper_inclusive_ = false;
};

template <typename T, typename GETTER_T, typename CMP_T>
class EdgePropertyCmpPredicate {
 public:
  using data_t = T;
  static constexpr bool is_dummy = false;

  EdgePropertyCmpPredicate(const GETTER_T& getter, const CMP_T& cmp)
      : getter_(getter), cmp_(cmp) {}
  ~EdgePropertyCmpPredicate() = default;

  bool operator()(label_t v_label, vid_t v, label_t nbr_label, vid_t nbr,
                  label_t edge_label, Direction dir,
                  const void* data_ptr) const {
    T val = getter_.get(v_label, v, nbr_label, nbr, edge_label, dir, data_ptr);
    return cmp_(val);
  }

 private:
  GETTER_T getter_;
  CMP_T cmp_;
};

template <typename T, typename GETTER_T, typename CMP_T>
class VertexPropertyCmpPredicate {
 public:
  using data_t = T;
  static constexpr bool is_dummy = false;

  VertexPropertyCmpPredicate(const GETTER_T& getter, const CMP_T& cmp)
      : getter_(getter), cmp_(cmp) {}

  bool operator()(label_t label, vid_t v) const {
    T val = getter_.get(label, v);
    return cmp_(val);
  }

 private:
  GETTER_T getter_;
  CMP_T cmp_;
};
struct SpecialPredicateConfig {
  std::string property_name;
  SPPredicateType ptype;
  std::vector<std::string> param_names;
  DataTypeId param_type;
  std::optional<Value> constant_value;
  std::vector<std::optional<Value>> range_values;
  bool lower_inclusive = true;
  bool upper_inclusive = false;
  // Additional BOOL vertex properties that must be true (conjunctive).
  std::vector<std::string> required_true_properties;

  const Value& comparison_value(const ParamsMap& params, size_t index = 0) const {
    if (!range_values.empty() && range_values.at(index)) { return *range_values.at(index); }
    if (constant_value) return *constant_value;
    const auto& name = param_names.at(index);
    const auto found = params.find(name);
    if (found == params.end())
      THROW_INVALID_ARGUMENT_EXCEPTION("Missing query parameter: " + name);
    return found->second;
  }
};

bool is_special_edge_predicate(const Schema& schema,
                               const std::vector<LabelTriplet>& labels,
                               const common::Expression& expr,
                               SpecialPredicateConfig& config);

bool is_special_vertex_predicate(const Schema& schema,
                                 const std::vector<label_t>& labels,
                                 const common::Expression& expr,
                                 SpecialPredicateConfig& config);

bool parse_special_vertex_predicates(
    const Schema& schema, const std::vector<label_t>& labels,
    const common::Expression& expr,
    std::vector<SpecialPredicateConfig>& configs);
// The typed comparison conjoined with BOOL property tests. The comparison is
// evaluated first; flags are read only for vertices that already qualify.
template <typename INNER, typename BOOL_GETTER_T>
class TruePropertiesConjunctionPredicate {
 public:
  using data_t = typename INNER::data_t;
  static constexpr bool is_dummy = false;

  TruePropertiesConjunctionPredicate(const INNER& inner, std::vector<BOOL_GETTER_T> flags)
      : inner_(inner), flags_(std::move(flags)) {}

  bool operator()(label_t label, vid_t v) const {
    if (!inner_(label, v)) return false;
    for (const auto& flag : flags_)
      if (!flag.get(label, v)) return false;
    return true;
  }

 private:
  INNER inner_;
  std::vector<BOOL_GETTER_T> flags_;
};

template <typename OP_T, typename CMP_T, typename... Args>
static neug::result<Context> dispatch_vertex_predicate_impl_cmp_type(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const ParamsMap& params,
    const CMP_T& cmp_val, Args&&... args) {
  if (expected_labels.size() == 1) {
    // single label
    label_t label = *expected_labels.begin();
    using GETTER_T = SLVertexPropertyGetter<typename CMP_T::data_t>;
    GETTER_T getter(graph, label, config.property_name);
    using PRED_T =
        VertexPropertyCmpPredicate<typename CMP_T::data_t, GETTER_T, CMP_T>;
    auto pred = PRED_T(getter, cmp_val);
    if (!config.required_true_properties.empty()) {
      using FLAG_T = SLVertexPropertyGetter<bool>;
      std::vector<FLAG_T> flags;
      for (const auto& name : config.required_true_properties)
        flags.emplace_back(graph, label, name);
      using AND_T = TruePropertiesConjunctionPredicate<PRED_T, FLAG_T>;
      auto conjunction = AND_T(pred, std::move(flags));
      return OP_T::template eval_with_predicate<AND_T>(
          conjunction, std::forward<Args>(args)...);
    }
    return OP_T::template eval_with_predicate<PRED_T>(
        pred, std::forward<Args>(args)...);
  } else {
    // multi labels
    using GETTER_T = MLVertexPropertyGetter<typename CMP_T::data_t>;
    GETTER_T getter(graph, config.property_name);
    using PRED_T =
        VertexPropertyCmpPredicate<typename CMP_T::data_t, GETTER_T, CMP_T>;
    auto pred = PRED_T(getter, cmp_val);
    if (!config.required_true_properties.empty()) {
      using FLAG_T = MLVertexPropertyGetter<bool>;
      std::vector<FLAG_T> flags;
      for (const auto& name : config.required_true_properties)
        flags.emplace_back(graph, name);
      using AND_T = TruePropertiesConjunctionPredicate<PRED_T, FLAG_T>;
      auto conjunction = AND_T(pred, std::move(flags));
      return OP_T::template eval_with_predicate<AND_T>(
          conjunction, std::forward<Args>(args)...);
    }
    return OP_T::template eval_with_predicate<PRED_T>(
        pred, std::forward<Args>(args)...);
  }
}

template <typename OP_T, typename T, typename... Args>
static neug::result<Context> dispatch_vertex_predicate_impl_typed(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const ParamsMap& params,
    Args&&... args) {
  auto get_value = [&](size_t index) -> T {
    const auto& value = config.comparison_value(params, index);
    if constexpr (std::is_same<T, std::string_view>::value) {
      std::string_view sw = StringValue::Get(value);
      return sw;
    } else {
      return value.template GetValue<T>();
    }
  };
  if (config.ptype == SPPredicateType::kPropertyLT) {
    using CMP_T = LTCmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyGT) {
    using CMP_T = GTCmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyEQ) {
    using CMP_T = EQCmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyLE) {
    using CMP_T = LECmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyGE) {
    using CMP_T = GECmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyNE) {
    using CMP_T = NECmp<T>;
    auto cmp_val = CMP_T(get_value(0));
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  } else if (config.ptype == SPPredicateType::kPropertyBetween) {
    using CMP_T = BetweenCmp<T>;
    auto cmp_val = CMP_T(get_value(0), get_value(1),
                         config.lower_inclusive, config.upper_inclusive);
    return dispatch_vertex_predicate_impl_cmp_type<OP_T, CMP_T>(
        graph, expected_labels, config, params, cmp_val,
        std::forward<Args>(args)...);
  }
  LOG(ERROR) << "Unsupported predicate type for special vertex predicate: "
             << static_cast<int>(config.ptype);
  RETURN_UNSUPPORTED_ERROR(
      "Unsupported predicate type for special vertex predicate");
}

struct NullComparisonVertexPredicate {
  static constexpr bool is_dummy = false;
  bool operator()(label_t, vid_t) const { return false; }
};

template <typename OP_T, typename... Args>
neug::result<Context> dispatch_vertex_predicate(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const ParamsMap& params,
    Args&&... args) {
  // Comparisons with NULL are UNKNOWN and do not pass a WHERE predicate.
  // Check before typed extraction, which cannot read a NULL value safely.
  bool null_comparison = config.constant_value && config.constant_value->IsNull();
  if (!config.constant_value) {
    for (size_t i = 0; i < config.param_names.size(); ++i) {
      null_comparison = null_comparison || config.comparison_value(params, i).IsNull();
    }
  }
  if (null_comparison) {
    return OP_T::template eval_with_predicate<NullComparisonVertexPredicate>(
        NullComparisonVertexPredicate{}, std::forward<Args>(args)...);
  }
  switch (config.param_type) {
#define TYPE_DISPATCHER(enum_val, type)                      \
  case DataTypeId::enum_val:                                 \
    return dispatch_vertex_predicate_impl_typed<OP_T, type>( \
        graph, expected_labels, config, params, std::forward<Args>(args)...);
    TYPE_DISPATCHER(kInt32, int32_t)
    TYPE_DISPATCHER(kInt64, int64_t)
    TYPE_DISPATCHER(kTimestampMs, DateTime)
    TYPE_DISPATCHER(kVarchar, std::string_view)
    TYPE_DISPATCHER(kDate, Date)
#undef TYPE_DISPATCHER
  default:
    break;
  }
  LOG(ERROR) << "Unsupported param type for special vertex predicate: "
             << static_cast<int>(config.param_type);
  RETURN_UNSUPPORTED_ERROR(
      "Unsupported param type for special vertex predicate");
}

class ConjunctionVertexPredicate {
 public:
  using term_t = std::function<bool(label_t, vid_t)>;

  ConjunctionVertexPredicate() = default;
  explicit ConjunctionVertexPredicate(std::vector<term_t> terms)
      : terms_(std::move(terms)) {}

  bool operator()(label_t label, vid_t v) const {
    for (const auto& term : terms_) {
      if (!term(label, v)) {
        return false;
      }
    }
    return true;
  }

 private:
  std::vector<term_t> terms_;
};

template <typename T, typename CMP_T>
static std::function<bool(label_t, vid_t)> make_vertex_cmp_term(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const CMP_T& cmp) {
  if (expected_labels.size() == 1) {
    label_t label = *expected_labels.begin();
    using GETTER_T = SLVertexPropertyGetter<T>;
    GETTER_T getter(graph, label, config.property_name);
    return [getter, cmp, label](label_t, vid_t v) {
      return cmp(getter.get(label, v));
    };
  }
  using GETTER_T = MLVertexPropertyGetter<T>;
  GETTER_T getter(graph, config.property_name);
  return [getter, cmp](label_t label, vid_t v) {
    return cmp(getter.get(label, v));
  };
}

template <typename T>
static std::function<bool(label_t, vid_t)> make_vertex_typed_term(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const ParamsMap& params) {
  auto get_value = [&](size_t index) -> T {
    const auto& value = config.comparison_value(params, index);
    if constexpr (std::is_same<T, std::string_view>::value) {
      return StringValue::Get(value);
    } else {
      return value.template GetValue<T>();
    }
  };
  switch (config.ptype) {
  case SPPredicateType::kPropertyLT: {
    using CMP_T = LTCmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyGT: {
    using CMP_T = GTCmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyEQ: {
    using CMP_T = EQCmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyLE: {
    using CMP_T = LECmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyGE: {
    using CMP_T = GECmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyNE: {
    using CMP_T = NECmp<T>;
    return make_vertex_cmp_term<T>(graph, expected_labels, config,
                                   CMP_T(get_value(0)));
  }
  case SPPredicateType::kPropertyBetween: {
    using CMP_T = BetweenCmp<T>;
    return make_vertex_cmp_term<T>(
        graph, expected_labels, config,
        CMP_T(get_value(0), get_value(1), config.lower_inclusive,
              config.upper_inclusive));
  }
  default:
    return std::function<bool(label_t, vid_t)>();
  }
}

static inline std::function<bool(label_t, vid_t)> make_vertex_typed_term(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const SpecialPredicateConfig& config, const ParamsMap& params) {
  switch (config.param_type) {
  case DataTypeId::kInt32:
    return make_vertex_typed_term<int32_t>(graph, expected_labels, config,
                                           params);
  case DataTypeId::kInt64:
    return make_vertex_typed_term<int64_t>(graph, expected_labels, config,
                                           params);
  case DataTypeId::kTimestampMs:
    return make_vertex_typed_term<DateTime>(graph, expected_labels, config,
                                            params);
  case DataTypeId::kVarchar:
    return make_vertex_typed_term<std::string_view>(graph, expected_labels,
                                                    config, params);
  case DataTypeId::kDate:
    return make_vertex_typed_term<Date>(graph, expected_labels, config,
                                        params);
  default:
    return std::function<bool(label_t, vid_t)>();
  }
}

template <typename OP_T, typename... Args>
neug::result<Context> dispatch_vertex_predicates(
    const IStorageInterface& graph, const std::set<label_t>& expected_labels,
    const std::vector<SpecialPredicateConfig>& configs,
    const ParamsMap& params, Args&&... args) {
  std::vector<ConjunctionVertexPredicate::term_t> terms;
  terms.reserve(configs.size());
  for (const auto& config : configs) {
    bool null_comparison =
        config.constant_value && config.constant_value->IsNull();
    if (!config.constant_value) {
      for (size_t i = 0; i < config.param_names.size(); ++i) {
        null_comparison =
            null_comparison || config.comparison_value(params, i).IsNull();
      }
    }
    if (null_comparison) {
      return OP_T::template eval_with_predicate<NullComparisonVertexPredicate>(
          NullComparisonVertexPredicate{}, std::forward<Args>(args)...);
    }
    auto term = make_vertex_typed_term(graph, expected_labels, config, params);
    if (!term) {
      RETURN_UNSUPPORTED_ERROR(
          "Unsupported predicate for special vertex scan conjunction");
    }
    terms.push_back(std::move(term));
  }
  return OP_T::template eval_with_predicate<ConjunctionVertexPredicate>(
      ConjunctionVertexPredicate(std::move(terms)),
      std::forward<Args>(args)...);
}

}  // namespace execution

}  // namespace neug
