/**
 * Copyright 2026 The PathFold Authors.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */
#include <iostream>
#include <limits>
#include <stdexcept>

#include "neug/execution/expression/accessors/const_accessor.h"
#include "neug/execution/expression/exprs/logical_expr.h"

using namespace neug;
using namespace neug::execution;

namespace {
class UnknownInteger final : public ExprBase, public RecordExprBase {
 public:
  const DataType& type() const override { static DataType unknown(DataTypeId::kUnknown); return unknown; }
  Value eval_record(const Context&, size_t) const override { return Value::INT64(42); }
  std::unique_ptr<BindedExprBase> bind(const IStorageInterface*, const ParamsMap&) const override {
    return std::make_unique<UnknownInteger>();
  }
};
class CountedList final : public ConstExpr {
 public:
  CountedList(Value value, std::shared_ptr<size_t> calls)
      : ConstExpr(value), value_(std::move(value)), calls_(std::move(calls)) {}
  Value eval_record(const Context&, size_t) const override { ++*calls_; return value_; }
  std::unique_ptr<BindedExprBase> bind(const IStorageInterface*, const ParamsMap&) const override {
    return std::make_unique<CountedList>(value_, calls_);
  }
 private:
  Value value_;
  std::shared_ptr<size_t> calls_;
};
class RowLists final : public RecordExprBase {
 public:
  explicit RowLists(std::vector<Value> lists) : lists_(std::move(lists)) {}
  const DataType& type() const override { return lists_.front().type(); }
  Value eval_record(const Context&, size_t row) const override { return lists_.at(row); }
 private:
  std::vector<Value> lists_;
};
class RowListExpr final : public ExprBase {
 public:
  explicit RowListExpr(std::vector<Value> lists) : lists_(std::move(lists)) {}
  const DataType& type() const override { return lists_.front().type(); }
  std::unique_ptr<BindedExprBase> bind(const IStorageInterface*, const ParamsMap&) const override {
    return std::make_unique<RowLists>(lists_);
  }
 private:
  std::vector<Value> lists_;
};
}

int main() {
  try {
    auto require = [](bool ok) { if (!ok) throw std::runtime_error("membership mismatch"); };
    auto list = [](int64_t start, size_t size) {
      std::vector<Value> members;
      for (size_t i = 0; i < size; ++i) members.push_back(Value::INT64(start + i));
      return Value::LIST(DataType::INT64, std::move(members));
    };
    auto check = [&](const Value& needle, const Value& keys, const Value& expected) {
      for (bool parameter : {false, true}) {
        std::unique_ptr<ExprBase> rhs = parameter
            ? std::unique_ptr<ExprBase>(std::make_unique<ParamExpr>("keys", keys.type()))
            : std::unique_ptr<ExprBase>(std::make_unique<ConstExpr>(keys));
        WithInExpr expression(std::make_unique<ConstExpr>(needle), std::move(rhs));
        ParamsMap parameters{{"keys", keys}};
        auto bound = expression.bind(nullptr, parameters);
        auto equal = [&](const Value& value) {
          require(value.IsNull() == expected.IsNull());
          if (!value.IsNull()) require(value.GetValue<bool>() == expected.GetValue<bool>());
        };
        equal(bound->Cast<RecordExprBase>().eval_record(Context(), 0));
        equal(bound->Cast<VertexExprBase>().eval_vertex(0, 0));
        equal(bound->Cast<EdgeExprBase>().eval_edge(LabelTriplet{0,0,0}, 0, 0, nullptr));
      }
    };
    for (size_t size : {0, 1, 31, 32, 64, 8192}) {
      const auto keys = list(0, size);
      check(Value::INT64(-1), keys, Value::BOOLEAN(false));
      check(Value::INT64(0), keys, Value::BOOLEAN(size > 0));
      check(Value::INT64(static_cast<int64_t>(size) - 1), keys, Value::BOOLEAN(size > 0));
      check(Value(DataType::INT64), keys, Value(DataType::BOOLEAN));
    }
    std::vector<Value> duplicate(64, Value::INT64(-7));
    duplicate.push_back(Value::INT64(std::numeric_limits<int64_t>::min()));
    duplicate.push_back(Value::INT64(std::numeric_limits<int64_t>::max()));
    const auto extremes = Value::LIST(DataType::INT64, std::vector<Value>(duplicate));
    check(Value::INT64(-7), extremes, Value::BOOLEAN(true));
    check(Value::INT64(std::numeric_limits<int64_t>::min()), extremes, Value::BOOLEAN(true));
    check(Value::INT64(std::numeric_limits<int64_t>::max()), extremes, Value::BOOLEAN(true));
    check(Value::INT64(0), extremes, Value::BOOLEAN(false));
    duplicate.push_back(Value(DataType::INT64));
    check(Value::INT64(-7), Value::LIST(DataType::INT64, std::vector<Value>(duplicate)), Value::BOOLEAN(true));
    check(Value::INT64(0), Value::LIST(DataType::INT64, std::vector<Value>(duplicate)), Value::BOOLEAN(false));
    check(Value::INT64(0), Value(extremes.type()), Value(DataType::BOOLEAN));
    WithInExpr rebound(std::make_unique<ConstExpr>(Value::INT64(42)),
                       std::make_unique<ParamExpr>("keys", extremes.type()));
    ParamsMap parameters{{"keys", list(0,64)}};
    auto old = rebound.bind(nullptr, parameters);
    parameters.insert_or_assign("keys", list(100,64));
    auto fresh = rebound.bind(nullptr, parameters);
    require(old->Cast<RecordExprBase>().eval_record(Context(),0).GetValue<bool>());
    require(!fresh->Cast<RecordExprBase>().eval_record(Context(),0).GetValue<bool>());
    WithInExpr rows(std::make_unique<ConstExpr>(Value::INT64(42)),
                    std::make_unique<RowListExpr>(std::vector<Value>{list(0,64),list(100,64)}));
    auto dynamic = rows.bind(nullptr, {});
    require(dynamic->Cast<RecordExprBase>().eval_record(Context(),0).GetValue<bool>());
    require(!dynamic->Cast<RecordExprBase>().eval_record(Context(),1).GetValue<bool>());
    auto calls = std::make_shared<size_t>(0);
    WithInExpr untyped(std::make_unique<UnknownInteger>(), std::make_unique<CountedList>(list(0,64), calls));
    auto cached = untyped.bind(nullptr, {});
    for (int i=0;i<512;++i)
      require(cached->Cast<RecordExprBase>().eval_record(Context(),i).GetValue<bool>());
    require(*calls==1);
    std::cout << "KEY_MEMBERSHIP_BOUNDARIES PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "KEY_MEMBERSHIP_BOUNDARIES FAIL " << error.what() << '\n';
    return 1;
  }
}
