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

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

#include "neug/compiler/common/types/types.h"

namespace neug {
namespace catalog {
class FillIndexAuxInfo;
class TableCatalogEntry;
}  // namespace catalog

namespace fill {

// Where an index's value lives (paper: the host of a path query (P, K, F)).
enum class HostKind : uint8_t {
  ExistingNode,  // a property of existing vertices
  ExistingRel,   // a property of existing edges: P traverses the host label
  DerivedRel,    // edges created by the FILL (shortcut), incl. variadic
};

// Physical layout of the materialized value: the public output columns and
// the hidden state columns FILL adds next to them.
struct StoredState {
  std::vector<std::string> publicColumns;
  std::optional<std::string> rowCount;        // hidden COUNT(*) per key
  std::vector<std::string> hiddenAggregates;  // hidden aggregate states
};

// Read-only view of what a FILL index is, computed from its serialized
// FillIndexAuxInfo (which it wraps; the catalog format is unchanged). The
// referenced aux info must outlive the definition.
class FillIndexDefinition {
 public:
  explicit FillIndexDefinition(const catalog::FillIndexAuxInfo& aux);

  const catalog::FillIndexAuxInfo& aux() const { return aux_; }
  const StoredState& state() const { return state_; }

  // True when the source pattern P traverses the relation `table`, i.e. a
  // REL FILL on `table` annotates existing edges.
  bool patternTraverses(common::table_id_t table) const;

  // Host kind of this index when its values are read from `hostTable`.
  HostKind host(common::table_id_t hostTable) const;

  // A stored column of `table` equal to the number of source rows per key:
  // the hidden row-count state, or a public COUNT(*) / COUNT(v) of a pattern
  // variable v (a graph identity is non-null in every source row). Empty when
  // the FILL stores neither, so the absence of a source row cannot be
  // observed (entry test psi, paper Sec. 4).
  std::string sourceRowCountColumn(
      const catalog::TableCatalogEntry* table) const;

 private:
  const catalog::FillIndexAuxInfo& aux_;
  StoredState state_;
};

}  // namespace fill
}  // namespace neug
