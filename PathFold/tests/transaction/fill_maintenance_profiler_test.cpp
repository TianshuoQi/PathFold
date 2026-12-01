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

#include <chrono>
#include <iostream>
#include <stdexcept>
#include <thread>

using Profiler = neug::FillMaintenanceProfiler;
using Clock = std::chrono::steady_clock;

void check(bool condition, const char* message) {
  if (!condition) throw std::runtime_error(message);
}

int main() {
  // A nested callback must not count its time twice. This bound is independent
  // of scheduler oversleep: the full parent interval is measured externally.
  Profiler::Begin();
  const auto before = Clock::now();
  {
    Profiler::Callback parent;
    {
      Profiler::Callback child;
      std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
  }
  const auto after = Clock::now();
  const auto nested = Profiler::End();
  check(nested.callbacks == 2 && nested.outermost_callbacks == 1, "Nested counts");
  check(nested.wall_ns > 0 && nested.wall_ns <=
            std::chrono::duration_cast<std::chrono::nanoseconds>(after - before).count(),
        "Nested time was counted more than once");

  Profiler::Begin();
  try {
    Profiler::Callback parent;
    Profiler::Callback child;
    throw std::runtime_error("injected");
  } catch (const std::runtime_error&) {}
  const auto aborted = Profiler::End();
  check(aborted.callbacks == 2 && aborted.outermost_callbacks == 1,
        "Exception unwinding did not balance callback depth");

  Profiler::Begin();
  neug::FillMaintenanceMeasurement other;
  std::thread worker([&] {
    Profiler::Begin();
    { Profiler::Callback callback; }
    other = Profiler::End();
  });
  worker.join();
  const auto isolated = Profiler::End();
  check(isolated.callbacks == 0 && isolated.wall_ns == 0 && other.callbacks == 1,
        "Measurement leaked between threads");

  { Profiler::Callback disabled; }
  Profiler::Begin();
  bool rejected = false;
  try { Profiler::Begin(); } catch (const std::logic_error&) { rejected = true; }
  const auto reset = Profiler::End();
  check(rejected && reset.callbacks == 0 && reset.wall_ns == 0,
        "Enable/reset contract failed");
  std::cout << "4 profiler checks passed (nesting, exception, threads, enable/reset)\n";
}
