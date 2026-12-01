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

#include "neug/fill/schema_facts.h"

#include <filesystem>
#include <fstream>
#include <sstream>
#include <map>
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include <stdexcept>

#include <glog/logging.h>
#include <yaml-cpp/yaml.h>

#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/main/client_context.h"

namespace neug::fill {

SchemaFacts SchemaFacts::parse(const std::string& text) {
  const auto root = YAML::Load(text);
  if (!root.IsMap())
    throw std::runtime_error("schema facts: the document is not a map");
  if (!root["schema_facts_version"] || root["schema_facts_version"].as<int>() != 1)
    throw std::runtime_error("schema facts: schema_facts_version must be 1");
  SchemaFacts facts;
  if (root["dataset"])
    facts.dataset_ = root["dataset"].as<std::string>();
  const auto functional = root["functional"];
  if (functional && !functional.IsSequence())
    throw std::runtime_error("schema facts: functional must be a sequence");
  for (const auto& entry : functional) {
    if (!entry.IsMap() || !entry["relation"] || !entry["from"])
      throw std::runtime_error("schema facts: each functional entry needs relation and from");
    const auto relation = entry["relation"].as<std::string>();
    const auto from = entry["from"].as<std::string>();
    if (relation.empty() || (from != "source" && from != "destination"))
      throw std::runtime_error("schema facts: from must be source or destination (" +
                               relation + ")");
    facts.functional_.insert({relation, from == "source"});
  }
  return facts;
}

SchemaFacts SchemaFacts::load(const std::string& directory) {
  const auto path = std::filesystem::path(directory) / kFileName;
  std::error_code error;
  if (directory.empty() || !std::filesystem::exists(path, error))
    return {};
  std::ifstream in(path);
  std::stringstream text;
  text << in.rdbuf();
  try {
    auto facts = parse(text.str());
    VLOG(1) << "Schema facts loaded from " << path.string() << ": dataset="
              << facts.dataset() << " functional=" << facts.size();
    return facts;
  } catch (const std::exception& e) {
    LOG(ERROR) << "Schema facts ignored, " << path.string() << " is malformed: " << e.what();
    return {};
  }
}

bool functionalRelation(const std::vector<catalog::TableCatalogEntry*>& entries,
                        bool fromSource, main::ClientContext& context) {
  if (entries.empty())
    return false;
  auto* catalog = context.getCatalog();
  const auto* facts = catalog->getSchemaFacts();
  if (fromSource && catalog::hasSchemaUniqueVariadicParent(entries)) return true;
  std::map<common::table_id_t, std::vector<const catalog::RelTableCatalogEntry*>> byStart;
  for (const auto* entry : entries) {
    if (entry == nullptr || entry->getType() != catalog::CatalogEntryType::REL_TABLE_ENTRY)
      return false;
    const auto& rel = entry->constCast<catalog::RelTableCatalogEntry>();
    byStart[fromSource ? rel.getSrcTableID() : rel.getDstTableID()].push_back(&rel);
    if (rel.isSingleMultiplicity(fromSource ? common::RelDataDirection::FWD
                                            : common::RelDataDirection::BWD))
      continue;
    if (facts == nullptr)
      return false;
    if (facts->declaresFunctional(rel.getName(), fromSource))
      continue;
    const auto* group = rel.getParentRelGroup(catalog, context.getTransaction());
    if (group == nullptr || !facts->declaresFunctional(group->getName(), fromSource))
      return false;
  }
  // Physical ONE constraints bound each member individually. Overlapping
  // source domains need a single declaration covering the entire group.
  for (const auto& [start, members] : byStart) {
    if (members.size() < 2) continue;
    const auto* group = members.front()->getParentRelGroup(catalog, context.getTransaction());
    if (!facts || !group || !facts->declaresFunctional(group->getName(), fromSource))
      return false;
    for (const auto* member : members)
      if (member->getParentRelGroup(catalog, context.getTransaction()) != group) return false;
  }
  return true;
}

}  // namespace neug::fill
