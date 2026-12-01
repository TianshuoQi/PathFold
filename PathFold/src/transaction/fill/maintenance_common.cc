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
#include "maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;

namespace {


// Reuse count workers on each calling thread. Count callbacks are synchronous
// and read-only until their caller merges and writes the result, so jobs never
// retain graph/transaction references beyond run(). Keeping workers alive also
// avoids repeatedly abandoning allocator heaps between DELETE and INSERT.
class CountWorkerPool {
 public:
  ~CountWorkerPool() {
    { std::lock_guard<std::mutex> lock(mutex_); stopping_ = true; }
    ready_.notify_all();
    for (auto& thread : threads_) thread.join();
  }
  void run(size_t count, const std::function<void(size_t)>& function) {
    if (count <= 1) { function(0); return; }
    {
      std::lock_guard<std::mutex> lock(mutex_);
      while (threads_.size() + 1 < count) {
        const size_t worker = threads_.size() + 1;
        threads_.emplace_back([this, worker] { work(worker); });
      }
      function_ = function;
      active_ = count; remaining_ = count - 1; error_ = nullptr; ++generation_;
    }
    ready_.notify_all();
    std::exception_ptr callerError;
    try { function(0); } catch (...) { callerError = std::current_exception(); }
    std::unique_lock<std::mutex> lock(mutex_);
    done_.wait(lock, [&] { return remaining_ == 0; });
    function_ = {};
    const auto error = callerError ? callerError : error_;
    lock.unlock();
    if (error) std::rethrow_exception(error);
  }
 private:
  void work(size_t worker) {
    size_t seen = 0;
    std::unique_lock<std::mutex> lock(mutex_);
    while (true) {
      ready_.wait(lock, [&] { return stopping_ || seen != generation_; });
      if (stopping_) return;
      seen = generation_;
      if (worker >= active_) continue;
      try {
        const auto function = function_;
        lock.unlock();
        function(worker);
        lock.lock();
      } catch (...) {
        if (!lock.owns_lock()) lock.lock();
        if (!error_) error_ = std::current_exception();
      }
      if (--remaining_ == 0) done_.notify_one();
    }
  }
  std::mutex mutex_;
  std::condition_variable ready_, done_;
  std::vector<std::thread> threads_;
  std::function<void(size_t)> function_;
  std::exception_ptr error_;
  size_t generation_ = 0, active_ = 0, remaining_ = 0;
  bool stopping_ = false;
};
}  // namespace

namespace fill_detail {


void RunCountWorkers(size_t count, const std::function<void(size_t)>& function) {
  thread_local CountWorkerPool pool;
  pool.run(count, function);
}

size_t MaintenancePoolThreads() {
  size_t threads = std::thread::hardware_concurrency();
  if (const char* value = fill::env(fill::Flag::FillMaintenanceMaxThreads)) {
    const long cap = std::atol(value);
    if (cap > 0)
      threads = threads == 0 ? static_cast<size_t>(cap)
                             : std::min(threads, static_cast<size_t>(cap));
  }
  return threads;
}

// Resolve a catalog table ID (oid_t) to a Schema vertex label (label_t).
label_t resolveVertexLabel(common::oid_t tableID,
                           const catalog::Catalog& catalog,
                           transaction::Transaction* txn,
                           const Schema& schema) {
  auto* entry = catalog.getTableCatalogEntry(txn, tableID);
  NEUG_ASSERT(entry != nullptr);
  return schema.get_vertex_label_id(entry->getName());
}

// Resolve a catalog table ID (oid_t) to a Schema edge label (label_t).
label_t resolveEdgeLabel(common::oid_t tableID, const catalog::Catalog& catalog,
                         transaction::Transaction* txn, const Schema& schema) {
  auto* entry = catalog.getTableCatalogEntry(txn, tableID);
  NEUG_ASSERT(entry != nullptr);
  std::string labelName = entry->getLabel(&catalog, txn);
  return schema.get_edge_label_id(labelName);
}

// Collect all schema vertex labels for a pattern node (handles multi-label).
std::vector<label_t> resolveAllNodeLabels(const common::NodeInfo& nodeInfo,
                                          const catalog::Catalog& catalog,
                                          transaction::Transaction* txn,
                                          const Schema& schema) {
  std::vector<label_t> labels;
  for (auto tableID : nodeInfo.nodeLabels) {
    labels.push_back(resolveVertexLabel(tableID, catalog, txn, schema));
  }
  return labels;
}

// Explicit integer aggregate arithmetic. Floating states from legacy catalogs
// must be rebuilt under a supported numeric contract; rounded SUM values
// cannot be made retractable by casting their deltas to another type.
Property TypedAdd(const Property& cur, const Property& contrib, int64_t sign,
                  DataTypeId targetType, bool wrappingSum) {
  if (targetType == DataTypeId::kDouble) {
    // Only proven nonnegative half-integer SUMs can register DOUBLE state.
    // Perform every merge/retraction on doubled integers. Bound the stored
    // value to 2^52 so multiplication/division by two and DOUBLE storage are
    // exact; arbitrary rounded floating accumulators never enter this path.
    const auto scaled = [](const Property& value) -> int64_t {
      if (value.type() == DataTypeId::kEmpty) return 0;
      if (value.type() != DataTypeId::kDouble)
        THROW_RUNTIME_ERROR("Exact half-integer FILL state has incompatible type");
      const double twice = value.as_double() * 2;
      if (!std::isfinite(twice) || std::abs(twice) > 0x1p53 ||
          std::trunc(twice) != twice)
        THROW_RUNTIME_ERROR("Exact half-integer FILL state exceeds its numeric domain");
      return static_cast<int64_t>(twice);
    };
    const __int128 next = static_cast<__int128>(scaled(cur)) +
                          static_cast<__int128>(sign) * scaled(contrib);
    constexpr int64_t maximum = int64_t{1} << 53;
    if (next < -maximum || next > maximum)
      THROW_RUNTIME_ERROR("Exact half-integer FILL aggregate overflow");
    return Property::from_double(static_cast<double>(static_cast<int64_t>(next)) / 2);
  }
  if (targetType != DataTypeId::kInt32 && targetType != DataTypeId::kInt64) {
    THROW_RUNTIME_ERROR(
        "FILL aggregate arithmetic requires supported signed-integer state; "
        "rebuild legacy floating or unsigned FILL definitions before updates");
  }
  if (cur.type() != DataTypeId::kEmpty && cur.type() != targetType) {
    THROW_RUNTIME_ERROR("FILL aggregate state has an incompatible stored type");
  }
  __int128 contribution = 0;
  switch (contrib.type()) {
  case DataTypeId::kInt32: contribution = contrib.as_int32(); break;
  case DataTypeId::kUInt32: contribution = contrib.as_uint32(); break;
  case DataTypeId::kInt64: contribution = contrib.as_int64(); break;
  case DataTypeId::kUInt64: contribution = contrib.as_uint64(); break;
  case DataTypeId::kEmpty: break;
  default:
    THROW_RUNTIME_ERROR(
        "FILL cannot add a floating or nonnumeric contribution to signed-integer "
        "aggregate state; rebuild the index with a signed-integer definition");
  }
  const __int128 current = cur.type() == DataTypeId::kEmpty ? 0 :
      (targetType == DataTypeId::kInt64 ? cur.as_int64() : cur.as_int32());
  if (wrappingSum) {
    const auto currentBits = static_cast<uint64_t>(current);
    const auto contributionBits = static_cast<uint64_t>(contribution);
    if (targetType == DataTypeId::kInt64) {
      return Property::from_int64(numeric::wrapAdd(
          numeric::fromIntegerBits<int64_t>(currentBits),
          numeric::wrapMul(sign,
              numeric::fromIntegerBits<int64_t>(contributionBits))));
    }
    return Property::from_int32(numeric::wrapAdd(
        numeric::fromIntegerBits<int32_t>(currentBits),
        numeric::wrapMul(static_cast<int32_t>(sign),
            numeric::fromIntegerBits<int32_t>(contributionBits))));
  }
  const __int128 result = current + static_cast<__int128>(sign) * contribution;
  const auto minimum = targetType == DataTypeId::kInt64
                           ? std::numeric_limits<int64_t>::min()
                           : std::numeric_limits<int32_t>::min();
  const auto maximum = targetType == DataTypeId::kInt64
                           ? std::numeric_limits<int64_t>::max()
                           : std::numeric_limits<int32_t>::max();
  if (result < minimum || result > maximum) {
    THROW_RUNTIME_ERROR("Integer overflow in FILL aggregate maintenance");
  }
  return targetType == DataTypeId::kInt64
             ? Property::from_int64(static_cast<int64_t>(result))
             : Property::from_int32(static_cast<int32_t>(result));
}

void ValidateStoredAggregateCount(
    const std::string& target,
    const PatternMaterializedIndex::AggregateColumnInfo& column,
    const Property& current, const Property& contribution, int64_t sign,
    const Property& value, vid_t anchorSrc,
    vid_t anchorDst) {
  if (column.funcType != AggregateFuncType::kCount)
    return;
  if ((value.type() == DataTypeId::kInt64 && value.as_int64() < 0) ||
      (value.type() == DataTypeId::kInt32 && value.as_int32() < 0)) {
    THROW_RUNTIME_ERROR(common::stringFormat(
        "FILL aggregate count underflow: target={} column={} property_id={} "
        "anchor_src={} anchor_dst={} current={} delta={}*{} next={}",
        target, column.targetPropName, column.targetPropId, anchorSrc,
        anchorDst, current.type() == DataTypeId::kEmpty ? "0" : current.to_string(),
        sign, contribution.type() == DataTypeId::kEmpty
                  ? "0" : contribution.to_string(),
        value.to_string()));
  }
}

bool IsNumericZero(const Property& value) {
  switch (value.type()) {
  case DataTypeId::kInt32:
    return value.as_int32() == 0;
  case DataTypeId::kUInt32:
    return value.as_uint32() == 0;
  case DataTypeId::kInt64:
    return value.as_int64() == 0;
  case DataTypeId::kUInt64:
    return value.as_uint64() == 0;
  case DataTypeId::kFloat:
    return value.as_float() == 0.0f;
  case DataTypeId::kDouble:
    return value.as_double() == 0.0;
  default:
    return false;
  }
}

}  // namespace fill_detail

}  // namespace neug
