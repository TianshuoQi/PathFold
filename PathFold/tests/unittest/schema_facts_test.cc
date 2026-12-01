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
#include <gtest/gtest.h>

#include <filesystem>
#include <fstream>
#include <stdexcept>

#include "neug/fill/schema_facts.h"

namespace neug::fill {
namespace {

TEST(SchemaFactsTest, ParsesFunctionalDeclarations) {
  const auto facts = SchemaFacts::parse(
      "schema_facts_version: 1\n"
      "dataset: ldbc-snb-bi\n"
      "functional:\n"
      "  - {relation: REPLYOF, from: source}\n"
      "  - {relation: CONTAINEROF, from: destination}\n");
  EXPECT_EQ(facts.dataset(), "ldbc-snb-bi");
  EXPECT_EQ(facts.size(), 2u);
  EXPECT_TRUE(facts.declaresFunctional("REPLYOF", true));
  EXPECT_FALSE(facts.declaresFunctional("REPLYOF", false));
  EXPECT_TRUE(facts.declaresFunctional("CONTAINEROF", false));
  // Names are exact: no prefix or middle-word matching.
  EXPECT_FALSE(facts.declaresFunctional("REPLYOF_COMMENT_POST", true));
  EXPECT_FALSE(facts.declaresFunctional("Comment_replyOf_Post", true));
}

TEST(SchemaFactsTest, RejectsMalformedDeclarations) {
  EXPECT_THROW(SchemaFacts::parse("functional: []\n"), std::runtime_error);
  EXPECT_THROW(SchemaFacts::parse("schema_facts_version: 2\nfunctional: []\n"), std::runtime_error);
  EXPECT_THROW(SchemaFacts::parse("schema_facts_version: 1\nfunctional:\n  - {relation: R, from: both}\n"),
               std::runtime_error);
  EXPECT_THROW(SchemaFacts::parse("schema_facts_version: 1\nfunctional:\n  - {relation: R}\n"),
               std::runtime_error);
}

TEST(SchemaFactsTest, LoadIgnoresAbsentAndMalformedFiles) {
  const auto directory = std::filesystem::temp_directory_path() / "neug_schema_facts_test";
  std::filesystem::remove_all(directory);
  std::filesystem::create_directories(directory);
  EXPECT_EQ(SchemaFacts::load(directory.string()).size(), 0u);
  {
    std::ofstream out(directory / SchemaFacts::kFileName);
    out << "schema_facts_version: 1\nfunctional:\n  - {relation: R, from: sideways}\n";
  }
  EXPECT_EQ(SchemaFacts::load(directory.string()).size(), 0u);
  {
    std::ofstream out(directory / SchemaFacts::kFileName);
    out << "schema_facts_version: 1\nfunctional:\n  - {relation: R, from: source}\n";
  }
  EXPECT_TRUE(SchemaFacts::load(directory.string()).declaresFunctional("R", true));
  std::filesystem::remove_all(directory);
}

}  // namespace
}  // namespace neug::fill
