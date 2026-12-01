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
// Optional, per-thread wall-time accounting for synchronous TP maintenance.
#pragma once

#include <chrono>
#include <cstdint>

namespace neug {

struct FillMaintenanceMeasurement {
  int64_t wall_ns = 0;
  uint64_t callbacks = 0;
  uint64_t outermost_callbacks = 0;
};

// Enable only around a measured transaction. Nested callbacks (e.g. ROOT_POST
// propagating to KNOWS) contribute wall time once, at their outermost callback.
// Existing per-target inclusive registry counters retain their old semantics.
class FillMaintenanceProfiler {
 public:
  static void Begin();
  static FillMaintenanceMeasurement End();

  class Callback {
   public:
    Callback();
    ~Callback();
    Callback(const Callback&) = delete;
    Callback& operator=(const Callback&) = delete;

   private:
    bool enabled_;
    bool outermost_ = false;
    std::chrono::steady_clock::time_point start_;
  };
};

}  // namespace neug
