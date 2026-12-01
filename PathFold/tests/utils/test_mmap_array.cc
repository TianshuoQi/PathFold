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

#include <gtest/gtest.h>
#include <unistd.h>

#include <filesystem>
#include <string>

#include "neug/utils/mmap_array.h"
#include "../test_paths.h"

namespace neug {
namespace test {
namespace {

class MmapArrayCheckpointTest : public ::testing::Test {
 protected:
  void SetUp() override {
    directory_ = (::neug::test::tmp_root() + "/neug_mmap_checkpoint_") + std::to_string(getpid());
    std::filesystem::remove_all(directory_);
    std::filesystem::create_directories(directory_);
    checkpoint_ = directory_ + "/checkpoint";
    runtime_ = directory_ + "/runtime";
    const int64_t values[] = {7, 11};
    write_file(checkpoint_, values, sizeof(int64_t), 2);
  }

  void TearDown() override { std::filesystem::remove_all(directory_); }

  void ExpectUnchangedCheckpoint() {
    mmap_array<int64_t> checkpoint;
    checkpoint.open(checkpoint_, false);
    ASSERT_EQ(checkpoint.size(), 2);
    EXPECT_EQ(checkpoint.get(0), 7);
    EXPECT_EQ(checkpoint.get(1), 11);
  }

  std::string directory_;
  std::string checkpoint_;
  std::string runtime_;
};

TEST_F(MmapArrayCheckpointTest, TouchIsolatesCleanPrivateMapping) {
  mmap_array<int64_t> array;
  array.open(checkpoint_, false);
  ASSERT_TRUE(array.can_link_backing_file());
  array.touch(runtime_);
  EXPECT_FALSE(std::filesystem::equivalent(checkpoint_, runtime_));
  ASSERT_EQ(array.size(), 2);
  EXPECT_EQ(array.get(1), 11);
  array.set(0, 99);
  ExpectUnchangedCheckpoint();
  array.resize(3);
  array.set(2, 23);
  ExpectUnchangedCheckpoint();
}

TEST_F(MmapArrayCheckpointTest, TouchPreservesPrivateChanges) {
  mmap_array<int64_t> array;
  array.open(checkpoint_, false);
  array.set(1, 42);
  array.touch(runtime_);
  EXPECT_EQ(array.get(1), 42);
  EXPECT_FALSE(std::filesystem::equivalent(checkpoint_, runtime_));
  ExpectUnchangedCheckpoint();
}

TEST_F(MmapArrayCheckpointTest,
       TouchIsolatesSharedMappingFromLinkedCheckpoint) {
  const auto old_runtime = directory_ + "/old_runtime";
  std::filesystem::create_hard_link(checkpoint_, old_runtime);
  mmap_array<int64_t> array;
  array.open(old_runtime, true);
  array.touch(runtime_);
  EXPECT_FALSE(std::filesystem::exists(old_runtime));
  EXPECT_FALSE(std::filesystem::equivalent(checkpoint_, runtime_));
  array.set(0, 99);
  ExpectUnchangedCheckpoint();
}

TEST_F(MmapArrayCheckpointTest, TouchSupportsEmptyMapping) {
  mmap_array<int64_t> array;
  array.touch(runtime_);
  EXPECT_EQ(array.size(), 0);
  EXPECT_TRUE(array.is_sync_to_file());
  array.resize(1);
  array.set(0, 99);
  EXPECT_EQ(array.get(0), 99);
  ExpectUnchangedCheckpoint();
}

TEST_F(MmapArrayCheckpointTest, TouchRejectsAnAliasedDestination) {
  std::filesystem::create_hard_link(checkpoint_, runtime_);
  mmap_array<int64_t> array;
  array.open(checkpoint_, false);
  EXPECT_THROW(array.touch(runtime_), exception::InvalidArgumentException);
  EXPECT_THROW(array.touch(checkpoint_), exception::InvalidArgumentException);
  ExpectUnchangedCheckpoint();
}

TEST_F(MmapArrayCheckpointTest, DumpStillLinksUntouchedPrivateMapping) {
  mmap_array<int64_t> array;
  array.open(checkpoint_, false);
  array.dump(runtime_);
  EXPECT_TRUE(std::filesystem::equivalent(checkpoint_, runtime_));
  ExpectUnchangedCheckpoint();
}

}  // namespace
}  // namespace test
}  // namespace neug
