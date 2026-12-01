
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
#include "neug/execution/expression/special_predicates.h"
#include <algorithm>
#include <cstdlib>
#include "neug/generated/proto/plan/expr.pb.h"

namespace neug {
namespace execution {
bool is_pk_oid_exact_check(const neug::Schema& schema, label_t label,
                           const common::Expression& expr) {
  if (expr.operators_size() != 3) {
    return false;
  }
  if (!(expr.operators(0).has_var() && expr.operators(0).var().has_property() &&
        expr.operators(0).var().property().has_key())) {
    auto& key = expr.operators(7).var().property().key();
    if (!(key.item_case() == common::NameOrId::ItemCase::kName &&
          key.name() == schema.get_vertex_primary_key_name(label))) {
      return false;
    }
    return false;
  }
  if (!(expr.operators(1).item_case() == common::ExprOpr::kLogical &&
        expr.operators(1).logical() == common::Logical::EQ)) {
    return false;
  }

  if (expr.operators(2).has_param()) {
    auto& p = expr.operators(2).param();
    auto name = p.name();
    // todo: check data type
    auto type_ = parse_from_ir_data_type(p.data_type());
    if (type_.id() != DataTypeId::kInt64) {
      return false;
    }
    return true;
  } else if (expr.operators(2).has_const_()) {
    auto& c = expr.operators(2).const_();
    if (c.item_case() == common::Value::kI64) {
      return true;
    } else {
      return false;
    }

  } else {
    return false;
  }
  return false;
}

SPPredicateType parse_sp_pred(const common::Expression& expr) {
  if (expr.operators_size() != 3) {
    return SPPredicateType::kUnknown;
  }

  if (!(expr.operators(0).has_var() &&
        expr.operators(0).var().has_property())) {
    return SPPredicateType::kUnknown;
  }
  if (!(expr.operators(1).item_case() == common::ExprOpr::ItemCase::kLogical)) {
    return SPPredicateType::kUnknown;
  }
  if (!expr.operators(2).has_param() && !expr.operators(2).has_const_()) {
    return SPPredicateType::kUnknown;
  }
  switch (expr.operators(1).logical()) {
  case common::Logical::GT:
    return SPPredicateType::kPropertyGT;
  case common::Logical::LT:
    return SPPredicateType::kPropertyLT;
  case common::Logical::LE:
    return SPPredicateType::kPropertyLE;
  case common::Logical::GE:
    return SPPredicateType::kPropertyGE;
  case common::Logical::EQ:
    return SPPredicateType::kPropertyEQ;
  case common::Logical::NE:
    return SPPredicateType::kPropertyNE;
  case common::Logical::WITHIN:
    return SPPredicateType::kWithIn;
  default:
    return SPPredicateType::kUnknown;
  }
}

bool is_special_edge_predicate(const Schema& schema,
                               const std::vector<LabelTriplet>& labels,
                               const common::Expression& expr,
                               SpecialPredicateConfig& config) {
  if (expr.operators_size() == 3) {
    const common::ExprOpr& op0 = expr.operators(0);
    if (!op0.has_var()) {
      return false;
    }
    if (!op0.var().has_property()) {
      return false;
    }
    if (!op0.var().property().has_key()) {
      return false;
    }
    if (!(op0.var().property().key().item_case() ==
          common::NameOrId::ItemCase::kName)) {
      return false;
    }

    config.property_name = op0.var().property().key().name();
    for (const auto& label : labels) {
      const auto& prop_names = schema.get_edge_property_names(
          label.src_label, label.dst_label, label.edge_label);
      if (std::find(prop_names.begin(), prop_names.end(),
                    config.property_name) == prop_names.end()) {
        return false;
      }
    }

    const common::ExprOpr& op1 = expr.operators(1);
    if (!(op1.item_case() == common::ExprOpr::kLogical)) {
      return false;
    }
    SPPredicateType ptype;
    if (op1.logical() == common::Logical::LT) {
      ptype = SPPredicateType::kPropertyLT;
    } else if (op1.logical() == common::Logical::GT) {
      ptype = SPPredicateType::kPropertyGT;
    } else if (op1.logical() == common::Logical::EQ) {
      ptype = SPPredicateType::kPropertyEQ;
    } else if (op1.logical() == common::Logical::LE) {
      ptype = SPPredicateType::kPropertyLE;
    } else if (op1.logical() == common::Logical::GE) {
      ptype = SPPredicateType::kPropertyGE;
    } else if (op1.logical() == common::Logical::NE) {
      ptype = SPPredicateType::kPropertyNE;
    } else {
      return false;
    }
    config.ptype = ptype;

    const common::ExprOpr& op2 = expr.operators(2);
    if (op2.has_to_datetime()) {
      // Literal timestamps use the same typed comparison as bound timestamps.
      // Do not reinterpret another property's storage as a timestamp.
      if (labels.empty()) {
        return false;
      }
      for (const auto& label : labels) {
        const auto& names = schema.get_edge_property_names(
            label.src_label, label.dst_label, label.edge_label);
        const auto property_id = std::distance(
            names.begin(), std::find(names.begin(), names.end(),
                                     config.property_name));
        const auto types = schema.get_edge_properties(
            label.src_label, label.dst_label, label.edge_label);
        if (types.at(property_id).id() != DataTypeId::kTimestampMs) {
          return false;
        }
      }
      config.param_type = DataTypeId::kTimestampMs;
      config.constant_value =
          Value::TIMESTAMPMS(DateTime(op2.to_datetime().datetime_str()));
      return true;
    }
    if (!op2.has_param()) {
      return false;
    }
    if (!op2.param().has_data_type()) {
      return false;
    }
    if (!(op2.param().data_type().type_case() ==
          common::IrDataType::TypeCase::kDataType)) {
      return false;
    }
    config.param_names.emplace_back(op2.param().name());
    config.param_type = parse_from_ir_data_type(op2.param().data_type()).id();
    return config.param_type == DataTypeId::kInt64 ||
           config.param_type == DataTypeId::kInt32 ||
           config.param_type == DataTypeId::kTimestampMs ||
           config.param_type == DataTypeId::kVarchar;
  }
  return false;
}

namespace {
bool timestamp_range_predicate(const Schema& schema,
                               const std::vector<label_t>& labels,
                               const common::Expression& expr,
                               SpecialPredicateConfig& config) {
  const auto* disabled = std::getenv("NEUG_DISABLE_TIMESTAMP_RANGE_PREDICATE");
  if ((disabled && std::string_view(disabled) == "1") ||
      labels.empty() || expr.operators_size() != 7) { return false; }
  const auto& first = expr.operators(0);
  const auto& second = expr.operators(4);
  if (!first.has_var() || !second.has_var() ||
      first.var().SerializeAsString() != second.var().SerializeAsString() ||
      !first.var().has_property() || !first.var().property().has_key() ||
      first.var().property().key().item_case() != common::NameOrId::kName ||
      !expr.operators(3).has_logical() || expr.operators(3).logical() != common::Logical::AND ||
      !expr.operators(1).has_logical() || !expr.operators(5).has_logical()) { return false; }
  const auto property = first.var().property().key().name();
  for (auto label : labels) {
    const auto& names = schema.get_vertex_property_names(label);
    const auto types = schema.get_vertex_properties(label);
    auto pos = std::find(names.begin(), names.end(), property);
    if (pos == names.end() || types.at(pos - names.begin()).id() != DataTypeId::kTimestampMs) { return false; }
  }
  auto lower = [](common::Logical op) { return op == common::Logical::GE || op == common::Logical::GT; };
  auto upper = [](common::Logical op) { return op == common::Logical::LE || op == common::Logical::LT; };
  int low = 0, high = 4;
  if (upper(expr.operators(1).logical()) && lower(expr.operators(5).logical())) { std::swap(low, high); }
  if (!lower(expr.operators(low + 1).logical()) || !upper(expr.operators(high + 1).logical())) { return false; }
  SpecialPredicateConfig parsed;
  parsed.property_name = property;
  parsed.ptype = SPPredicateType::kPropertyBetween;
  parsed.param_type = DataTypeId::kTimestampMs;
  parsed.lower_inclusive = expr.operators(low + 1).logical() == common::Logical::GE;
  parsed.upper_inclusive = expr.operators(high + 1).logical() == common::Logical::LE;
  for (int offset : {low + 2, high + 2}) {
    const auto& bound = expr.operators(offset);
    if (bound.has_to_datetime()) {
      parsed.range_values.emplace_back(Value::TIMESTAMPMS(DateTime(bound.to_datetime().datetime_str())));
      parsed.param_names.emplace_back();
    } else if (bound.has_param() && bound.param().has_data_type() &&
               bound.param().data_type().has_data_type() &&
               parse_from_ir_data_type(bound.param().data_type()).id() == DataTypeId::kTimestampMs) {
      parsed.range_values.emplace_back(std::nullopt);
      parsed.param_names.push_back(bound.param().name());
    } else { return false; }
  }
  config = std::move(parsed);
  VLOG(1) << "Using typed timestamp range predicate";
  return true;
}

// Top-level conjuncts of an infix predicate, with redundant enclosing braces
// removed. Any non-AND logical operator at depth zero makes it non-conjunctive.
bool split_conjuncts(const google::protobuf::RepeatedPtrField<common::ExprOpr>& ops, int begin,
                     int end, std::vector<std::pair<int, int>>& out) {
  while (end - begin >= 2 && ops.Get(begin).has_brace() &&
         ops.Get(begin).brace() == common::ExprOpr::LEFT_BRACE &&
         ops.Get(end - 1).has_brace() && ops.Get(end - 1).brace() == common::ExprOpr::RIGHT_BRACE) {
    int depth = 0;
    bool encloses = true;
    for (int i = begin; i < end; ++i) {
      if (ops.Get(i).has_brace())
        depth += ops.Get(i).brace() == common::ExprOpr::LEFT_BRACE ? 1 : -1;
      if (depth == 0 && i + 1 < end) { encloses = false; break; }
    }
    if (!encloses) break;
    ++begin;
    --end;
  }
  int depth = 0, start = begin;
  bool split = false;
  for (int i = begin; i < end; ++i) {
    const auto& op = ops.Get(i);
    if (op.has_brace()) {
      depth += op.brace() == common::ExprOpr::LEFT_BRACE ? 1 : -1;
      if (depth < 0) return false;
      continue;
    }
    if (depth == 0 && op.has_logical() && op.logical() == common::Logical::AND) {
      if (i == start || !split_conjuncts(ops, start, i, out)) return false;
      start = i + 1;
      split = true;
    } else if (depth == 0 && op.has_logical() &&
               (op.logical() == common::Logical::OR || op.logical() == common::Logical::NOT)) {
      return false;
    }
  }
  if (depth != 0 || start >= end) return false;
  if (split) return split_conjuncts(ops, start, end, out);
  out.emplace_back(begin, end);
  return true;
}

// A special vertex predicate conjoined with plain BOOL property tests (e.g. a
// FILL presence flag added by an index rewrite). Without this form the whole
// conjunction falls back to the generic evaluator over every vertex.
bool special_with_true_properties(const Schema& schema, const std::vector<label_t>& labels,
                                  const common::Expression& expr,
                                  SpecialPredicateConfig& config) {
  if (labels.empty()) return false;
  std::vector<std::pair<int, int>> conjuncts;
  if (!split_conjuncts(expr.operators(), 0, expr.operators_size(), conjuncts) ||
      conjuncts.size() < 2) return false;
  common::Expression rest;
  std::vector<std::string> flags;
  for (const auto& [begin, end] : conjuncts) {
    if (end - begin == 1 && expr.operators(begin).has_var()) {
      const auto& op = expr.operators(begin);
      if (!op.var().has_property() || !op.var().property().has_key() ||
          op.var().property().key().item_case() != common::NameOrId::kName) return false;
      const auto& name = op.var().property().key().name();
      for (auto label : labels) {
        const auto& names = schema.get_vertex_property_names(label);
        const auto types = schema.get_vertex_properties(label);
        auto pos = std::find(names.begin(), names.end(), name);
        if (pos == names.end() || types.at(pos - names.begin()).id() != DataTypeId::kBoolean ||
            schema.get_vertex_primary_key_name(label) == name) return false;
      }
      flags.push_back(name);
      continue;
    }
    if (rest.operators_size() > 0) rest.add_operators()->set_logical(common::Logical::AND);
    for (int i = begin; i < end; ++i) *rest.add_operators() = expr.operators(i);
  }
  if (flags.empty() || rest.operators_size() == 0) return false;
  SpecialPredicateConfig parsed;
  if (!is_special_vertex_predicate(schema, labels, rest, parsed) ||
      !parsed.required_true_properties.empty()) return false;
  parsed.required_true_properties = std::move(flags);
  config = std::move(parsed);
  VLOG(1) << "Using special vertex predicate with BOOL property conjuncts";
  return true;
}
}  // namespace

bool is_special_vertex_predicate(const Schema& schema,
                                 const std::vector<label_t>& labels,
                                 const common::Expression& expr,
                                 SpecialPredicateConfig& config) {
  if (timestamp_range_predicate(schema, labels, expr, config)) { return true; }
  if (special_with_true_properties(schema, labels, expr, config)) { return true; }
  if (expr.operators_size() == 3) {
    const common::ExprOpr& op0 = expr.operators(0);
    if (!op0.has_var()) {
      return false;
    }
    if (!op0.var().has_property()) {
      return false;
    }
    if (!op0.var().property().has_key()) {
      return false;
    }
    if (!(op0.var().property().key().item_case() ==
          common::NameOrId::ItemCase::kName)) {
      return false;
    }

    config.property_name = op0.var().property().key().name();
    for (const auto& label : labels) {
      const auto& pk = schema.get_vertex_primary_key_name(label);
      if (config.property_name == pk) {
        continue;
      }
      const auto& prop_names = schema.get_vertex_property_names(label);
      if (std::find(prop_names.begin(), prop_names.end(),
                    config.property_name) == prop_names.end()) {
        return false;
      }
    }

    const common::ExprOpr& op1 = expr.operators(1);
    if (!(op1.item_case() == common::ExprOpr::kLogical)) {
      return false;
    }
    SPPredicateType ptype;
    if (op1.logical() == common::Logical::LT) {
      ptype = SPPredicateType::kPropertyLT;
    } else if (op1.logical() == common::Logical::GT) {
      ptype = SPPredicateType::kPropertyGT;
    } else if (op1.logical() == common::Logical::EQ) {
      ptype = SPPredicateType::kPropertyEQ;
    } else if (op1.logical() == common::Logical::LE) {
      ptype = SPPredicateType::kPropertyLE;
    } else if (op1.logical() == common::Logical::GE) {
      ptype = SPPredicateType::kPropertyGE;
    } else if (op1.logical() == common::Logical::NE) {
      ptype = SPPredicateType::kPropertyNE;
    } else {
      return false;
    }
    config.ptype = ptype;

    const common::ExprOpr& op2 = expr.operators(2);
    // A non-primary, single-label STRING column has the same typed equality
    // semantics for a literal and a bound string. Avoid widening other cases.
    if (op2.has_const_() && op2.const_().item_case() == common::Value::kStr &&
        config.ptype == SPPredicateType::kPropertyEQ && labels.size() == 1) {
      const auto* disabled = std::getenv("NEUG_DISABLE_LITERAL_STRING_PREDICATE");
      if (disabled != nullptr && std::string_view(disabled) == "1") { return false; }
      const auto label = labels.front();
      const auto names = schema.get_vertex_property_names(label);
      const auto types = schema.get_vertex_properties(label);
      if (schema.get_vertex_primary_key_name(label) == config.property_name) { return false; }
      for (size_t i = 0; i < names.size(); ++i) {
        if (names[i] == config.property_name && types[i].id() == DataTypeId::kVarchar) {
          config.param_type = DataTypeId::kVarchar;
          config.constant_value = Value::STRING(op2.const_().str());
          VLOG(1) << "Using typed literal string equality predicate";
          return true;
        }
      }
      return false;
    }
    if (!op2.has_param()) {
      return false;
    }
    if (!op2.param().has_data_type()) {
      return false;
    }
    if (!(op2.param().data_type().type_case() ==
          common::IrDataType::TypeCase::kDataType)) {
      return false;
    }
    config.param_names.push_back(op2.param().name());
    config.param_type = parse_from_ir_data_type(op2.param().data_type()).id();
    return config.param_type == DataTypeId::kInt64 ||
           config.param_type == DataTypeId::kInt32 ||
           config.param_type == DataTypeId::kTimestampMs ||
           config.param_type == DataTypeId::kVarchar;
  } else if (expr.operators_size() == 7) {
    // between
    const common::ExprOpr& op0 = expr.operators(0);
    if (!op0.has_var()) {
      return false;
    }
    if (!op0.var().has_property()) {
      return false;
    }
    if (!op0.var().property().has_key()) {
      return false;
    }
    if (!(op0.var().property().key().item_case() ==
          common::NameOrId::ItemCase::kName)) {
      return false;
    }
    config.property_name = op0.var().property().key().name();

    const common::ExprOpr& op1 = expr.operators(1);
    if (!(op1.item_case() == common::ExprOpr::kLogical)) {
      return false;
    }

    const common::ExprOpr& op2 = expr.operators(2);
    if (!op2.has_param()) {
      return false;
    }
    if (!op2.param().has_data_type()) {
      return false;
    }
    if (!(op2.param().data_type().type_case() ==
          common::IrDataType::TypeCase::kDataType)) {
      return false;
    }
    config.param_names.push_back(op2.param().name());

    const common::ExprOpr& op3 = expr.operators(3);
    if (!(op3.item_case() == common::ExprOpr::kLogical)) {
      return false;
    }
    if (op3.logical() != common::Logical::AND) {
      return false;
    }

    const common::ExprOpr& op4 = expr.operators(4);
    if (!op4.has_var()) {
      return false;
    }
    if (!op4.var().has_property()) {
      return false;
    }
    if (!op4.var().property().has_key()) {
      return false;
    }
    if (!(op4.var().property().key().item_case() ==
          common::NameOrId::ItemCase::kName)) {
      return false;
    }
    if (config.property_name != op4.var().property().key().name()) {
      return false;
    }

    const common::ExprOpr& op5 = expr.operators(5);
    if (!(op5.item_case() == common::ExprOpr::kLogical)) {
      return false;
    }
    const common::ExprOpr& op6 = expr.operators(6);
    if (!op6.has_param()) {
      return false;
    }
    if (!op6.param().has_data_type()) {
      return false;
    }
    if (!(op6.param().data_type().type_case() ==
          common::IrDataType::TypeCase::kDataType)) {
      return false;
    }
    config.param_names.push_back(op6.param().name());
    if (op1.logical() == common::Logical::LT &&
        op5.logical() == common::Logical::GE) {
      std::swap(config.param_names[0], config.param_names[1]);
    } else if (op1.logical() == common::Logical::GE &&
               op5.logical() == common::Logical::LT) {
    } else {
      return false;
    }
    auto type = parse_from_ir_data_type(op2.param().data_type());
    auto type1 = parse_from_ir_data_type(op6.param().data_type());
    if (type != type1) {
      return false;
    }
    config.ptype = SPPredicateType::kPropertyBetween;
    config.param_type = type.id();
    return config.param_type == DataTypeId::kInt64 ||
           config.param_type == DataTypeId::kInt32 ||
           config.param_type == DataTypeId::kTimestampMs ||
           config.param_type == DataTypeId::kVarchar;
  }
  return false;
}

namespace {

DataTypeId vertex_typed_property_type(const Schema& schema,
                                      const std::vector<label_t>& labels,
                                      const std::string& property_name) {
  DataTypeId type = DataTypeId::kInvalid;
  for (auto label : labels) {
    if (schema.get_vertex_primary_key_name(label) == property_name) { continue; }
    const auto& names = schema.get_vertex_property_names(label);
    auto pos = std::find(names.begin(), names.end(), property_name);
    if (pos == names.end()) { return DataTypeId::kInvalid; }
    const auto& types = schema.get_vertex_properties(label);
    auto id = types.at(pos - names.begin()).id();
    if (type == DataTypeId::kInvalid) {
      type = id;
    } else if (type != id) {
      return DataTypeId::kInvalid;
    }
  }
  return type;
}

bool is_typed_vertex_param_type(DataTypeId type) {
  return type == DataTypeId::kInt64 || type == DataTypeId::kInt32 ||
         type == DataTypeId::kTimestampMs || type == DataTypeId::kVarchar ||
         type == DataTypeId::kDate;
}

bool parse_vertex_bound(const Schema& schema,
                        const std::vector<label_t>& labels,
                        const common::ExprOpr& bound,
                        DataTypeId property_type, SPPredicateType ptype,
                        const std::string& property_name,
                        SpecialPredicateConfig& config) {
  if (bound.has_to_date()) {
    if (property_type != DataTypeId::kDate) { return false; }
    config.param_type = DataTypeId::kDate;
    config.constant_value = Value::DATE(Date(bound.to_date().date_str()));
    return true;
  }
  if (bound.has_to_datetime()) {
    if (property_type != DataTypeId::kTimestampMs) { return false; }
    config.param_type = DataTypeId::kTimestampMs;
    config.constant_value =
        Value::TIMESTAMPMS(DateTime(bound.to_datetime().datetime_str()));
    return true;
  }
  if (bound.has_const_()) {
    const auto& value = bound.const_();
    if (value.item_case() == common::Value::kStr &&
        ptype == SPPredicateType::kPropertyEQ && labels.size() == 1) {
      const auto* disabled = std::getenv("NEUG_DISABLE_LITERAL_STRING_PREDICATE");
      if (disabled != nullptr && std::string_view(disabled) == "1") {
        return false;
      }
      if (property_type != DataTypeId::kVarchar) { return false; }
      if (schema.get_vertex_primary_key_name(labels.front()) == property_name) {
        return false;
      }
      config.param_type = DataTypeId::kVarchar;
      config.constant_value = Value::STRING(value.str());
      return true;
    }
    if (value.item_case() == common::Value::kI64 &&
        property_type == DataTypeId::kInt64) {
      config.param_type = DataTypeId::kInt64;
      config.constant_value = Value::INT64(value.i64());
      return true;
    }
    if (value.item_case() == common::Value::kI32 &&
        property_type == DataTypeId::kInt32) {
      config.param_type = DataTypeId::kInt32;
      config.constant_value = Value::INT32(value.i32());
      return true;
    }
    return false;
  }
  if (bound.has_param() && bound.param().has_data_type() &&
      bound.param().data_type().type_case() ==
          common::IrDataType::TypeCase::kDataType) {
    auto type = parse_from_ir_data_type(bound.param().data_type()).id();
    if (!is_typed_vertex_param_type(type)) { return false; }
    // Date and timestamp columns are 4-byte and 8-byte values respectively;
    // never re-read them through a param type of another width.
    if (type == DataTypeId::kDate && property_type != DataTypeId::kDate) {
      return false;
    }
    config.param_names.push_back(bound.param().name());
    config.param_type = type;
    return true;
  }
  return false;
}

bool parse_vertex_cmp_term(const Schema& schema,
                           const std::vector<label_t>& labels,
                           const common::Expression& expr, size_t base,
                           SpecialPredicateConfig& config) {
  const common::ExprOpr& op0 = expr.operators(base);
  if (!op0.has_var() || !op0.var().has_property() ||
      !op0.var().property().has_key() ||
      op0.var().property().key().item_case() !=
          common::NameOrId::ItemCase::kName) {
    return false;
  }
  config.property_name = op0.var().property().key().name();
  const common::ExprOpr& op1 = expr.operators(base + 1);
  if (op1.item_case() != common::ExprOpr::kLogical) { return false; }
  SPPredicateType ptype;
  switch (op1.logical()) {
  case common::Logical::LT:
    ptype = SPPredicateType::kPropertyLT;
    break;
  case common::Logical::GT:
    ptype = SPPredicateType::kPropertyGT;
    break;
  case common::Logical::EQ:
    ptype = SPPredicateType::kPropertyEQ;
    break;
  case common::Logical::LE:
    ptype = SPPredicateType::kPropertyLE;
    break;
  case common::Logical::GE:
    ptype = SPPredicateType::kPropertyGE;
    break;
  case common::Logical::NE:
    ptype = SPPredicateType::kPropertyNE;
    break;
  default:
    return false;
  }
  config.ptype = ptype;
  auto property_type =
      vertex_typed_property_type(schema, labels, config.property_name);
  return parse_vertex_bound(schema, labels, expr.operators(base + 2),
                            property_type, ptype, config.property_name, config);
}

bool parse_vertex_range_term(const Schema& schema,
                             const std::vector<label_t>& labels,
                             const common::Expression& expr, size_t base,
                             SpecialPredicateConfig& config) {
  const auto* disabled = std::getenv("NEUG_DISABLE_TIMESTAMP_RANGE_PREDICATE");
  if ((disabled && std::string_view(disabled) == "1") || labels.empty()) {
    return false;
  }
  const auto& first = expr.operators(base);
  const auto& second = expr.operators(base + 4);
  if (!first.has_var() || !second.has_var() ||
      first.var().SerializeAsString() != second.var().SerializeAsString() ||
      !first.var().has_property() || !first.var().property().has_key() ||
      first.var().property().key().item_case() != common::NameOrId::kName ||
      !expr.operators(base + 3).has_logical() ||
      expr.operators(base + 3).logical() != common::Logical::AND ||
      !expr.operators(base + 1).has_logical() ||
      !expr.operators(base + 5).has_logical()) {
    return false;
  }
  auto lower = [](common::Logical op) {
    return op == common::Logical::GE || op == common::Logical::GT;
  };
  auto upper = [](common::Logical op) {
    return op == common::Logical::LE || op == common::Logical::LT;
  };
  int low = 0, high = 4;
  if (upper(expr.operators(base + 1).logical()) &&
      lower(expr.operators(base + 5).logical())) {
    std::swap(low, high);
  }
  if (!lower(expr.operators(base + low + 1).logical()) ||
      !upper(expr.operators(base + high + 1).logical())) {
    return false;
  }
  const auto property = first.var().property().key().name();
  auto property_type = vertex_typed_property_type(schema, labels, property);
  SpecialPredicateConfig parsed;
  parsed.property_name = property;
  parsed.ptype = SPPredicateType::kPropertyBetween;
  parsed.lower_inclusive =
      expr.operators(base + low + 1).logical() == common::Logical::GE;
  parsed.upper_inclusive =
      expr.operators(base + high + 1).logical() == common::Logical::LE;
  bool have_type = false;
  for (int order : {low, high}) {
    SpecialPredicateConfig bound_config;
    bound_config.property_name = property;
    if (!parse_vertex_bound(schema, labels,
                            expr.operators(base + order + 2), property_type,
                            parsed.ptype, property, bound_config)) {
      return false;
    }
    if (!have_type) {
      parsed.param_type = bound_config.param_type;
      have_type = true;
    } else if (parsed.param_type != bound_config.param_type) {
      return false;
    }
    parsed.range_values.push_back(bound_config.constant_value);
    parsed.param_names.push_back(bound_config.param_names.empty()
                                     ? std::string()
                                     : bound_config.param_names.front());
  }
  config = std::move(parsed);
  VLOG(1) << "Using typed vertex range predicate";
  return true;
}

bool collect_vertex_predicate_terms(const Schema& schema,
                                    const std::vector<label_t>& labels,
                                    const common::Expression& expr, size_t begin,
                                    size_t end,
                                    std::vector<SpecialPredicateConfig>& configs) {
  while (end - begin >= 2) {
    const auto& first = expr.operators(begin);
    if (!(first.has_brace() &&
          first.brace() == common::ExprOpr::LEFT_BRACE)) {
      break;
    }
    int depth = 0;
    size_t match = end;
    for (size_t i = begin; i < end; ++i) {
      const auto& op = expr.operators(i);
      if (!op.has_brace()) { continue; }
      if (op.brace() == common::ExprOpr::LEFT_BRACE) {
        ++depth;
      } else if (--depth == 0) {
        match = i;
        break;
      }
    }
    if (match + 1 != end) { break; }
    ++begin;
    --end;
  }
  int depth = 0;
  size_t split = end;
  for (size_t i = begin; i < end; ++i) {
    const auto& op = expr.operators(i);
    if (op.has_brace()) {
      if (op.brace() == common::ExprOpr::LEFT_BRACE) {
        ++depth;
      } else if (--depth < 0) {
        return false;
      }
    } else if (depth == 0 &&
               op.item_case() == common::ExprOpr::kLogical &&
               op.logical() == common::Logical::AND) {
      split = i;
      break;
    }
  }
  if (depth != 0) { return false; }
  if (split != end) {
    return collect_vertex_predicate_terms(schema, labels, expr, begin, split,
                                          configs) &&
           collect_vertex_predicate_terms(schema, labels, expr, split + 1, end,
                                          configs);
  }
  SpecialPredicateConfig config;
  const size_t count = end - begin;
  if (count == 3) {
    if (!parse_vertex_cmp_term(schema, labels, expr, begin, config)) {
      return false;
    }
  } else if (count == 7) {
    if (!parse_vertex_range_term(schema, labels, expr, begin, config)) {
      return false;
    }
  } else {
    return false;
  }
  configs.push_back(std::move(config));
  return true;
}

}  // namespace

bool parse_special_vertex_predicates(
    const Schema& schema, const std::vector<label_t>& labels,
    const common::Expression& expr,
    std::vector<SpecialPredicateConfig>& configs) {
  configs.clear();
  if (labels.empty() || expr.operators_size() == 0) { return false; }
  if (!collect_vertex_predicate_terms(schema, labels, expr, 0,
                                      expr.operators_size(), configs)) {
    configs.clear();
    return false;
  }
  return !configs.empty();
}

}  // namespace execution
}  // namespace neug
