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

#include <unistd.h>

#include <filesystem>
#include <string>

namespace neug::test {

// Scratch root of this test process: <TMPDIR>/neug-tests-<pid>. ctest sets
// TMPDIR to a directory inside the build tree. A per-process root keeps
// parallel test processes and different users from sharing a directory.
inline const std::string& tmp_root() {
  static const std::string root = [] {
    auto path = std::filesystem::temp_directory_path() /
                ("neug-tests-" + std::to_string(::getpid()));
    std::filesystem::create_directories(path);
    return path.string();
  }();
  return root;
}

}  // namespace neug::test
