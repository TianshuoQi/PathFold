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

#include <cstdlib>
#include <filesystem>
#include <string>
#include <utility>
#include <vector>

#include "neug/storages/csr/mutable_csr.h"

namespace neug {
namespace test {
namespace {

class MutableCsrCheckpointTest : public ::testing::TestWithParam<int> {
 protected:
  void SetUp() override {
    const auto* configured = std::getenv("TMPDIR");
    directory_ = (std::filesystem::path(configured ? configured : "/tmp") /
                  ("neug_csr_checkpoint_" + std::to_string(getpid()))).string();
    std::filesystem::remove_all(directory_);
    std::filesystem::create_directories(directory_ + "/before");
    std::filesystem::create_directories(directory_ + "/after");
    std::filesystem::create_directories(tmp_dir(directory_));
    MutableCsr<int64_t> seed;
    seed.resize(1);
    seed.batch_put_edges({0, 0}, {1, 2}, {7, 11});
    seed.dump("edges", directory_ + "/before");
  }

  void TearDown() override { std::filesystem::remove_all(directory_); }

  void Open(MutableCsr<int64_t>& csr) {
    switch (GetParam()) {
    case 0:
      csr.open("edges", directory_ + "/before", directory_);
      break;
    case 1:
      csr.open_in_memory(directory_ + "/before/edges");
      break;
    default:
      csr.open_with_hugepages(directory_ + "/before/edges");
      break;
    }
  }

  static std::vector<std::pair<vid_t, int64_t>> Values(
      const MutableCsr<int64_t>& csr) {
    std::vector<std::pair<vid_t, int64_t>> result;
    const auto edges = csr.get_generic_view(10).get_edges(0);
    for (auto it = edges.begin(); it != edges.end(); ++it)
      result.emplace_back(it.get_vertex(),
                          *static_cast<const int64_t*>(it.get_data_ptr()));
    return result;
  }

  void ChangeExistingEdges(MutableCsr<int64_t>& csr) {
    const auto edges = csr.get_generic_view(0).get_edges(0);
    EdgeDataAccessor accessor(DataTypeId::kInt64, nullptr);
    accessor.set_data(edges.begin(), Property::from_int64(99), 1);
    csr.delete_edge(0, 1, 2);
    EXPECT_EQ(Values(csr), (std::vector<std::pair<vid_t, int64_t>>{{1, 99}}));
  }

  void ExpectOriginalCheckpoint() {
    MutableCsr<int64_t> original;
    original.open_in_memory(directory_ + "/before/edges");
    EXPECT_EQ(original.edge_num(), 2);
    EXPECT_EQ(Values(original),
              (std::vector<std::pair<vid_t, int64_t>>{{1, 7}, {2, 11}}));
  }

  std::string directory_;
};

TEST_P(MutableCsrCheckpointTest, RuntimeWritesLeaveCheckpointUnchanged) {
  {
    MutableCsr<int64_t> csr;
    Open(csr);
    if (GetParam() == 0) {
      EXPECT_FALSE(
          std::filesystem::equivalent(directory_ + "/before/edges.nbr",
                                      tmp_dir(directory_) + "/edges.nbr"));
    }
    ChangeExistingEdges(csr);
    ExpectOriginalCheckpoint();
  }
  ExpectOriginalCheckpoint();
}

TEST_P(MutableCsrCheckpointTest, CheckpointRetainsPropertyUpdateAndDeletion) {
  {
    MutableCsr<int64_t> csr;
    Open(csr);
    ChangeExistingEdges(csr);
    // No compaction or adjacency growth: exercise the contiguous dump path.
    csr.dump("edges", directory_ + "/after");
  }
  EXPECT_FALSE(std::filesystem::equivalent(directory_ + "/before/edges.nbr",
                                           directory_ + "/after/edges.nbr"));
  ExpectOriginalCheckpoint();
  MutableCsr<int64_t> recovered;
  recovered.open_in_memory(directory_ + "/after/edges");
  EXPECT_EQ(recovered.edge_num(), 1);
  EXPECT_EQ(Values(recovered),
            (std::vector<std::pair<vid_t, int64_t>>{{1, 99}}));
}

TEST_P(MutableCsrCheckpointTest, ResetTimestampsPersistsWithoutRevivingDeletedEdges) {
  {
    MutableCsr<int64_t> csr;
    Open(csr);
    ChangeExistingEdges(csr);
    csr.reset_timestamp();
    auto edges = csr.get_generic_view(0).get_edges(0);
    ASSERT_NE(edges.begin(), edges.end());
    EXPECT_EQ(edges.begin().get_timestamp(), 0);
    EXPECT_EQ(edges.begin().get_vertex(), 1);
    csr.dump("edges", directory_ + "/after");
  }
  ExpectOriginalCheckpoint();
  MutableCsr<int64_t> recovered;
  recovered.open_in_memory(directory_ + "/after/edges");
  EXPECT_EQ(recovered.edge_num(), 1);
  auto edges = recovered.get_generic_view(0).get_edges(0);
  auto it = edges.begin();
  ASSERT_NE(it, edges.end());
  EXPECT_EQ(it.get_timestamp(), 0);
  EXPECT_EQ(it.get_vertex(), 1);
  EXPECT_EQ(*static_cast<const int64_t*>(it.get_data_ptr()), 99);
  ++it;
  EXPECT_EQ(it, edges.end());
}

INSTANTIATE_TEST_SUITE_P(MemoryLevels, MutableCsrCheckpointTest,
                         ::testing::Values(0, 1, 2));

}  // namespace
}  // namespace test
}  // namespace neug
