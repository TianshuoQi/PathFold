/**
 * Copyright 2020 Alibaba Group Holding Limited.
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

#include <set>
#include <string>
#include <utility>
#include <vector>

namespace neug {
namespace catalog {
class TableCatalogEntry;
}  // namespace catalog
namespace main {
class ClientContext;
}  // namespace main

namespace fill {

// Cardinality facts of a database's schema (audit A9, design 3.1). A relation
// is functional in a direction when each vertex reaches at most one vertex
// over it in that direction. Two sources prove it:
//   1. catalog multiplicity (MANY_ONE / ONE_MANY / ONE_ONE of the relation);
//   2. the dataset declaration stored with the database, the file
//      <database>/schema_facts.yaml, read when the database is opened:
//
//        schema_facts_version: 1
//        dataset: ldbc-snb-bi            # informational
//        functional:
//          - {relation: REPLYOF, from: source}        # a Comment replies to
//          one Message
//          - {relation: CONTAINEROF, from: destination} # a Post lies in one
//          Forum
//
//      `relation` is a relationship table name or a relationship group name
//      (a group covers its <group>_<src>_<dst> tables); names are exact.
//      Templates for known datasets are in tools/schema_facts/.
// Nothing is assumed from relation names.
class SchemaFacts {
 public:
  static constexpr const char* kFileName = "schema_facts.yaml";

  // The declaration in `directory`, or no declarations when the file is
  // absent. A malformed file is reported and ignored (no rewrite then relies
  // on it, which is the safe direction).
  static SchemaFacts load(const std::string& directory);
  // Parses declaration text; throws std::runtime_error when it is malformed.
  static SchemaFacts parse(const std::string& text);

  bool declaresFunctional(const std::string& relation, bool fromSource) const {
    return functional_.contains({relation, fromSource});
  }
  size_t size() const { return functional_.size(); }
  const std::string& dataset() const { return dataset_; }

 private:
  std::string dataset_;
  std::set<std::pair<std::string, bool>> functional_;
};

// True when every entry is a relationship table that is functional when
// traversed from its source (fromSource) or from its destination, by catalog
// multiplicity or by the declaration loaded with the context's catalog.
bool functionalRelation(const std::vector<catalog::TableCatalogEntry*>& entries,
                        bool fromSource, main::ClientContext& context);

}  // namespace fill
}  // namespace neug
