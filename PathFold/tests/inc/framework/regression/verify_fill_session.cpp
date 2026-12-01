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
// Exercise the production TP request path without an HTTP listener.
#include "neug/main/neug_db.h"
#include "neug/main/connection.h"
#include "neug/server/neug_db_session.h"
#include "neug/transaction/embedded_transaction.h"
#include <filesystem>
#include <iostream>
#include <stdexcept>
#include <thread>
#include <unistd.h>

int main() {
  char directory[] = "/tmp/neug_fill_session_XXXXXX";
  if (!mkdtemp(directory)) return 1;
  try {
    neug::NeugDBConfig config(directory);
    config.checkpoint_on_close = false;
    config.compact_on_close = false;
    config.thread_num = 1;
    neug::NeugDB db;
    db.Open(config);
    auto connection = db.Connect();
    for (const char* query : {
        "CREATE NODE TABLE N(id INT64,c INT64 DEFAULT 0,x INT64 DEFAULT 0,PRIMARY KEY(id))",
        "CREATE REL TABLE R(FROM N TO N)",
        "CREATE (:N {id:1})",
        "FILL N(c) FROM (MATCH(a:N)-[:R]->(b:N)-[:R]->(c:N) RETURN c.id,count(*))"}) {
      auto result = connection->Query(query);
      if (!result) throw std::runtime_error(result.error().error_message());
    }
    auto versions = std::make_shared<neug::TPVersionManager>();
    versions->init_ts(0, 1);
    neug::Allocator allocator(neug::MemoryStrategy::kMemoryOnly, "");
    neug::DummyWalWriter wal;
    wal.open();
    neug::NeugDBSession session(db.graph(), db.GetPlanner(), db.GetQueryCache(),
        versions, allocator, wal, config, 0, &db.getFillIndexRegistry());
    std::exception_ptr error;
    std::thread worker([&] {
      try {
        auto insert = session.Eval(R"json({"query":"CREATE (:N {id:2})-[:R]->(:N {id:3})-[:R]->(:N {id:4})","access_mode":"i"})json");
        if (!insert) throw std::runtime_error(insert.error().error_message());
        auto read = session.Eval(R"json({"query":"MATCH(n:N {id:4}) RETURN n.c","access_mode":"r"})json");
        if (!read) throw std::runtime_error(read.error().error_message());
        neug::QueryResponse response;
        if (!response.ParseFromString(*read) || response.row_count() != 1 ||
            response.arrays(0).int64_array().values(0) != 1)
          throw std::runtime_error("A35: explicit insert did not maintain the two-hop count");
        auto invalid = session.Eval(R"json({"query":"MATCH(n:N) SET n.x=7","access_mode":"i"})json");
        if (invalid) throw std::runtime_error("A35: insert mode accepted an update");
      } catch (...) { error = std::current_exception(); }
    });
    worker.join();
    if (error) std::rethrow_exception(error);
    connection->Close();
    db.Close();
    std::cout << "SESSION_INSERT_AUDIT PASS\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL " << error.what() << " database=" << directory << '\n';
    return 1;
  }
}
