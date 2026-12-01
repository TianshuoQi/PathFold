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
#pragma once

#include <chrono>
#include <cstdint>
#include <iostream>
#include <memory>
#include <string>
#include <utility>
#include <vector>

namespace neug {

namespace execution {

class TimerUnit {
 public:
  TimerUnit() : start_() {}
  ~TimerUnit() = default;

  void start() { start_ = std::chrono::steady_clock::now(); }

  double elapsed() const {
    auto end = std::chrono::steady_clock::now();
    return std::chrono::duration<double, std::milli>(end - start_).count();
  }

 private:
  std::chrono::steady_clock::time_point start_;
};

class OprTimer {
 public:
  OprTimer()
      : children_(), next_(nullptr), name_(""), time_(0.0), numTuples_(0) {
    id_ = reinterpret_cast<int64_t>(this) & 0xFFFFFFFF;
  }

  void set_name(const std::string& name) { name_ = name; }

  const std::string& name() const { return name_; }

  int64_t id() const { return id_; }

  void add_child(std::unique_ptr<OprTimer>&& child) {
    children_.emplace_back(std::move(child));
  }

  void set_next(std::unique_ptr<OprTimer>&& next) { next_ = std::move(next); }

  void record(const TimerUnit& tu) { time_ += tu.elapsed(); }

  void add_num_tuples(uint64_t num) { numTuples_ += num; }

  void mark_fill_writeback_covered() { fill_writeback_covered_ = true; }
  void add_fill_writeback_ns(int64_t ns) {
    fill_writeback_ns_ += ns;
    ++fill_writeback_events_;
  }
  void mark_fill_writeback_uncovered() { fill_writeback_covered_ = false; }
  uint64_t fill_writeback_events() const { return fill_writeback_events_; }
  bool fill_writeback_covered() const { return fill_writeback_covered_; }
  int64_t fill_writeback_ns() const { return fill_writeback_ns_; }

  ~OprTimer() = default;

  OprTimer* next() { return next_.get(); }

  const OprTimer* next() const { return next_.get(); }

  const std::vector<std::unique_ptr<OprTimer>>& children() const {
    return children_;
  }

  double self_elapsed_ms() const { return time_; }

  uint64_t num_tuples() const { return numTuples_; }

  void output(const std::string& prefix, std::ostream& os) const {
    os << prefix << name_ << " elapsed: " << time_ << " ms, " << numTuples_
       << " tuples" << std::endl;
    int idx = 0;
    std::string child_prefix = prefix + "         ";
    for (const auto& child : children_) {
      os << child_prefix << "child " << idx++ << ":" << std::endl;
      child->output(child_prefix, os);
    }
    if (next_) {
      next_->output(prefix, os);
    }
  }

  OprTimer& operator+=(const OprTimer& other);

  double elapsed() const {
    double time = time_;
    auto next = next_.get();
    while (next) {
      time += next->time_;
      next = next->next_.get();
    }
    return time;
  }

 private:
  std::vector<std::unique_ptr<OprTimer>> children_;
  std::unique_ptr<OprTimer> next_;
  std::string name_;
  double time_ = 0.0;
  int64_t id_;
  uint64_t numTuples_;
  int64_t fill_writeback_ns_ = 0;
  uint64_t fill_writeback_events_ = 0;
  bool fill_writeback_covered_ = false;
};

}  // namespace execution

}  // namespace neug
