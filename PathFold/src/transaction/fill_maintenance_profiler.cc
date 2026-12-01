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
#include "neug/transaction/fill_maintenance_profiler.h"

#include <stdexcept>

namespace neug {
namespace {
struct MeasurementState {
  bool enabled = false;
  uint64_t depth = 0;
  FillMaintenanceMeasurement measurement;
};
thread_local MeasurementState state;
}  // namespace

void FillMaintenanceProfiler::Begin() {
  if (state.enabled || state.depth != 0)
    throw std::logic_error("FILL maintenance measurement already active");
  state = {};
  state.enabled = true;
}

FillMaintenanceMeasurement FillMaintenanceProfiler::End() {
  if (!state.enabled || state.depth != 0)
    throw std::logic_error("FILL maintenance measurement is not complete");
  state.enabled = false;
  return state.measurement;
}

FillMaintenanceProfiler::Callback::Callback() : enabled_(state.enabled) {
  if (!enabled_) return;
  outermost_ = state.depth++ == 0;
  ++state.measurement.callbacks;
  if (outermost_) {
    ++state.measurement.outermost_callbacks;
    start_ = std::chrono::steady_clock::now();
  }
}

FillMaintenanceProfiler::Callback::~Callback() {
  if (!enabled_) return;
  if (outermost_) {
    state.measurement.wall_ns +=
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start_).count();
  }
  --state.depth;
}
}  // namespace neug
