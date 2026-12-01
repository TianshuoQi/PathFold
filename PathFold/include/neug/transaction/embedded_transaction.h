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
#pragma once

#include "neug/execution/execute/query_cache.h"
#include "neug/transaction/update_transaction.h"
#include "neug/transaction/version_manager.h"
#include "neug/transaction/wal/dummy_wal_writer.h"

namespace neug {
class EmbeddedVersionManager final : public IVersionManager {
 public:
  void init_ts(uint32_t, int) override {}
  uint32_t acquire_read_timestamp() override { return 0; }
  void release_read_timestamp() override {}
  uint32_t acquire_insert_timestamp() override { return 0; }
  void release_insert_timestamp(uint32_t) override {}
  uint32_t acquire_update_timestamp() override { return 0; }
  void release_update_timestamp(uint32_t) override {}
  bool revert_update_timestamp(uint32_t) override { return true; }
  void clear() override {}
};

// One embedded statement owns one undo log. Persistence is still a durable
// database checkpoint; a dummy WAL is not advertised as a durable commit.
struct EmbeddedTransaction {
  EmbeddedVersionManager versions;
  DummyWalWriter wal;
  execution::LocalQueryCache cache;
  UpdateTransaction transaction;
  StorageTPUpdateInterface storage;
  EmbeddedTransaction(PropertyGraph& graph, Allocator& allocator,
                      std::shared_ptr<execution::GlobalQueryCache> global,
                      FillIndexMaintenanceRegistry* registry,
                      timestamp_t timestamp = 0)
      : cache(global ? std::move(global)
                     : std::make_shared<execution::GlobalQueryCache>(nullptr)),
        transaction(graph, allocator, wal, versions, cache, timestamp,
                    registry),
        storage(transaction) {
    wal.open();
  }
};
}  // namespace neug
