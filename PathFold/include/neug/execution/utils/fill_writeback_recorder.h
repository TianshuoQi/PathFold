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

#include <chrono>
#include <type_traits>
#include <utility>

#include "neug/execution/utils/opr_timer.h"

namespace neug::execution {

inline thread_local OprTimer* active_fill_writeback_timer = nullptr;

// The operator owns the FILL timer; storage calls below this scope record only
// their actual mutation phase, leaving batch decoding and lookups in compute.
class ScopedFillWritebackCapture {
 public:
  explicit ScopedFillWritebackCapture(OprTimer* timer, bool expect_write = false)
      : timer_(timer), previous_(active_fill_writeback_timer),
        events_before_(timer ? timer->fill_writeback_events() : 0),
        expect_write_(expect_write) {
    if (timer) active_fill_writeback_timer = timer;
  }
  ~ScopedFillWritebackCapture() {
    active_fill_writeback_timer = previous_;
    if (timer_ && expect_write_ &&
        timer_->fill_writeback_events() == events_before_)
      timer_->mark_fill_writeback_uncovered();
  }

 private:
  OprTimer* timer_;
  OprTimer* previous_;
  uint64_t events_before_;
  bool expect_write_;
};

template <typename Action>
decltype(auto) MeasureFillExecutionWrite(Action&& action) {
  auto* timer = active_fill_writeback_timer;
  if (!timer) return action();
  const auto started = std::chrono::steady_clock::now();
  if constexpr (std::is_void_v<std::invoke_result_t<Action&>>) {
    action();
    timer->add_fill_writeback_ns(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - started).count());
  } else {
    auto result = action();
    timer->add_fill_writeback_ns(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - started).count());
    return result;
  }
}

// Record the wall time around a storage-writing call or serial write phase.
// A bulk storage API may use workers internally; time its enclosing call once.
class ScopedFillWriteback {
 public:
  explicit ScopedFillWriteback(OprTimer* timer)
      : timer_(timer), started_(timer ? std::chrono::steady_clock::now()
                                      : std::chrono::steady_clock::time_point{}) {}

  ~ScopedFillWriteback() {
    if (timer_) {
      timer_->add_fill_writeback_ns(
          std::chrono::duration_cast<std::chrono::nanoseconds>(
              std::chrono::steady_clock::now() - started_).count());
    }
  }

 private:
  OprTimer* timer_;
  std::chrono::steady_clock::time_point started_;
};

}  // namespace neug::execution
