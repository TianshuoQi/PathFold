/** Copyright 2020 Alibaba Group Holding Limited.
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

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <fstream>
#include <thread>

#if defined(__linux__)
#include <unistd.h>
#endif

namespace neug {

struct ProcessRssProfile {
  uint64_t start_bytes = 0;
  uint64_t peak_bytes = 0;
};

// Samples process-wide resident memory while one statement is active. For
// concurrent statements, the value includes memory used by every active task.
class ProcessRssSampler {
 public:
  explicit ProcessRssSampler(bool enabled) : enabled_(enabled) {
    if (!enabled_) {
      return;
    }
    start_bytes_ = ReadResidentBytes();
    peak_bytes_ = start_bytes_;
    sampler_ = std::thread([this]() {
      while (!stop_.load(std::memory_order_relaxed)) {
        peak_bytes_ = std::max(peak_bytes_, ReadResidentBytes());
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
      }
    });
  }

  ProcessRssSampler(const ProcessRssSampler&) = delete;
  ProcessRssSampler& operator=(const ProcessRssSampler&) = delete;

  ~ProcessRssSampler() { Finish(); }

  ProcessRssProfile Finish() {
    if (!enabled_ || finished_) {
      return {start_bytes_, peak_bytes_};
    }
    stop_.store(true, std::memory_order_relaxed);
    if (sampler_.joinable()) {
      sampler_.join();
    }
    peak_bytes_ = std::max(peak_bytes_, ReadResidentBytes());
    finished_ = true;
    return {start_bytes_, peak_bytes_};
  }

 private:
  static uint64_t ReadResidentBytes() {
#if defined(__linux__)
    std::ifstream statm("/proc/self/statm");
    uint64_t total_pages = 0;
    uint64_t resident_pages = 0;
    if (!(statm >> total_pages >> resident_pages)) {
      return 0;
    }
    const auto page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0) {
      return 0;
    }
    return resident_pages * static_cast<uint64_t>(page_size);
#else
    return 0;
#endif
  }

  bool enabled_ = false;
  bool finished_ = false;
  std::atomic<bool> stop_{false};
  std::thread sampler_;
  uint64_t start_bytes_ = 0;
  uint64_t peak_bytes_ = 0;
};

}  // namespace neug
