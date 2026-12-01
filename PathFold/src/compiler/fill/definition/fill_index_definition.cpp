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

#include "neug/fill/definition.h"

#include <algorithm>
#include <cctype>
#include <unordered_set>

#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/table_catalog_entry.h"
#include "neug/compiler/common/constants.h"

namespace neug {
namespace fill {

using catalog::FillEntryType;
using catalog::IndexColumnType;
using common::InternalKeyword;
using common::LogicalTypeID;

FillIndexDefinition::FillIndexDefinition(const catalog::FillIndexAuxInfo& aux)
    : aux_(aux) {
  for (const auto& column : aux.getTargetColumns()) {
    if (column.starts_with(InternalKeyword::FILL_ROW_COUNT_STATE_PREFIX)) {
      if (!state_.rowCount.has_value())
        state_.rowCount = column;
    } else if (column.starts_with(
                   InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) {
      state_.hiddenAggregates.push_back(column);
    } else {
      state_.publicColumns.push_back(column);
    }
  }
}

bool FillIndexDefinition::patternTraverses(common::table_id_t table) const {
  const auto& rels = aux_.getPatternIR().relsInfo;
  return std::any_of(rels.begin(), rels.end(), [&](const auto& rel) {
    return std::find(rel.relLabels.begin(), rel.relLabels.end(), table) !=
           rel.relLabels.end();
  });
}

HostKind FillIndexDefinition::host(common::table_id_t hostTable) const {
  switch (aux_.getFillType()) {
  case FillEntryType::NODE:
    return HostKind::ExistingNode;
  case FillEntryType::REL:
    return patternTraverses(hostTable) ? HostKind::ExistingRel
                                       : HostKind::DerivedRel;
  default:
    return HostKind::DerivedRel;
  }
}

std::string FillIndexDefinition::sourceRowCountColumn(
    const catalog::TableCatalogEntry* table) const {
  const auto& info = aux_;
  const auto usable = [&](const std::string& column) {
    return table != nullptr && table->containsProperty(column) &&
           table->getProperty(column).getType().getLogicalTypeID() ==
               LogicalTypeID::INT64;
  };
  if (const auto hidden = info.getRowCountColumn();
      !hidden.empty() && usable(hidden)) {
    return hidden;
  }
  const auto upper = [](std::string text) {
    std::erase_if(text, [](unsigned char ch) { return std::isspace(ch); });
    std::transform(text.begin(), text.end(), text.begin(),
                   [](unsigned char ch) { return std::toupper(ch); });
    return text;
  };
  std::unordered_set<std::string> variables;
  for (const auto& node : info.getPatternIR().nodesInfo)
    if (!node.varName.empty())
      variables.insert(upper(node.varName));
  for (const auto& rel : info.getPatternIR().relsInfo)
    if (!rel.varName.empty())
      variables.insert(upper(rel.varName));
  const auto& targets = info.getTargetColumns();
  const auto& metadata = info.getIndexColumnInfos();
  for (size_t i = 0; i < targets.size() && i < metadata.size(); ++i) {
    if (targets[i].starts_with(InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) ||
        metadata[i] == nullptr || !usable(targets[i])) {
      continue;
    }
    std::string spelling, function;
    if (metadata[i]->columnType == IndexColumnType::NODE_AGGREGATE) {
      const auto& column =
          static_cast<const catalog::NodeAggregationIndexColnumInfo&>(
              *metadata[i]);
      spelling = column.nameTemplate;
      function = column.aggregateFuncName;
    } else if (metadata[i]->columnType == IndexColumnType::REL_AGGREGATE) {
      const auto& column =
          static_cast<const catalog::RelIndexColnumInfo&>(*metadata[i]);
      spelling = column.nameTemplate;
      function = column.aggregateFuncName;
    } else {
      continue;
    }
    spelling = upper(spelling);
    function = upper(function);
    if (!function.empty() && function != "COUNT" && function != "COUNT_STAR") {
      continue;
    }
    if (!spelling.starts_with("COUNT(") || !spelling.ends_with(")"))
      continue;
    const auto argument = spelling.substr(6, spelling.size() - 7);
    if (argument == "*" || variables.contains(argument))
      return targets[i];
  }
  return {};
}

}  // namespace fill
}  // namespace neug
