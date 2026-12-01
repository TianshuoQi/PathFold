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
#include "maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;

namespace {



// Names bound from GOptPlanner::SourceDependencies::WindowedThreadSum and the
// pattern's labels; the factory validates them against physical tables.
struct SparseWindowProof {
  std::string person, forum, post, comment;
  std::string knows, creator, reply, container;
  std::string dateProperty, from, through;
};

// The single label of a pattern node, if it has exactly one.
std::optional<label_t> SingleLabel(const std::set<label_t>& labels) {
  return labels.size() == 1 ? std::optional<label_t>{*labels.begin()}
                            : std::nullopt;
}

// The edge label shared by every physical table of a pattern relationship.
std::optional<label_t> SingleEdgeLabel(
    const std::vector<EdgeTableSubscription>& tables) {
  if (tables.empty()) return std::nullopt;
  for (const auto& table : tables)
    if (table.edge_label != tables.front().edge_label) return std::nullopt;
  return tables.front().edge_label;
}

// The label of a two-label message node that is not the root label.
std::optional<label_t> OtherMessageLabel(const std::set<label_t>& message,
                                         label_t root) {
  if (message.size() != 2 || !message.contains(root)) return std::nullopt;
  return *message.begin() == root ? *message.rbegin() : *message.begin();
}
// Parse a numeric literal from a string position. Returns the parsed value
// and advances the position past the number.
double parseDoubleAt(const std::string& s, size_t& pos) {
  while (pos < s.size() && !std::isdigit(s[pos]) && s[pos] != '.' &&
         s[pos] != '-') {
    ++pos;
  }
  if (pos >= s.size())
    return 0.0;
  char* end = nullptr;
  double val = std::strtod(s.c_str() + pos, &end);
  if (end != nullptr)
    pos = end - s.c_str();
  return val;
}
}  // namespace


// ---------------------------------------------------------------------------
// RegisterFillIndexMaintainers — unified registration for all FILL index types
// ---------------------------------------------------------------------------

// The forest strategy needs at most one outgoing parent across the entire
// recursive relation. A ONE destination multiplicity on each child table is
// insufficient when a relation group has two tables with the same source
// label: each table can independently hold an outgoing edge.
static bool VariadicParentIsSchemaUnique(const catalog::FillIndexAuxInfo& aux,
                                         const catalog::Catalog& catalog,
                                         transaction::Transaction* txn) {
  if (!aux.isVariadicRelIndex()) return false;
  const auto& rels = aux.getPatternIR().relsInfo;
  if (rels.size() != 1 || rels.front().relLabels.empty()) return false;
  std::vector<catalog::TableCatalogEntry*> entries;
  for (auto id : rels.front().relLabels) {
    auto* entry = catalog.getTableCatalogEntry(txn, id);
    if (entry == nullptr) return false;
    if (std::find(entries.begin(), entries.end(), entry) == entries.end())
      entries.push_back(entry);
  }
  return catalog::hasSchemaUniqueVariadicParent(entries);
}

static bool HasMultipleVariadicParents(const catalog::FillIndexAuxInfo& aux,
                                const catalog::Catalog& catalog,
                                transaction::Transaction* txn,
                                const Schema& schema, PropertyGraph& graph) {
  if (!aux.isVariadicRelIndex() || aux.requiresSourceRecompute() ||
      aux.getSourceQuery().empty())
    return false;
  const auto& rels = aux.getPatternIR().relsInfo;
  if (rels.size() != 1 || rels.front().relLabels.empty()) return false;
  const auto root = resolveVertexLabel(aux.getDstTableId(), catalog, txn, schema);
  const auto base = resolveEdgeLabel(rels.front().relLabels.front(), catalog,
                                     txn, schema);
  std::optional<label_t> child;
  for (const auto& [key, edgeSchema] : schema.get_all_edge_schemas()) {
    (void) edgeSchema;
    const auto [source, destination, edge] = schema.parse_edge_label(key);
    if (edge == base && destination == root && source != root) {
      if (child && *child != source) return false;
      child = source;
    }
  }
  if (!child) return false;
  const bool hasChild = schema.edge_triplet_valid(*child, *child, base);
  const bool hasRoot = schema.edge_triplet_valid(*child, root, base);
  if (!hasChild && !hasRoot) return false;
  std::optional<GenericView> childView, rootView;
  if (hasChild)
    childView.emplace(graph.GetGenericOutgoingGraphView(*child, *child, base, 0));
  if (hasRoot)
    rootView.emplace(graph.GetGenericOutgoingGraphView(*child, root, base, 0));
  bool multiple = false;
  graph.GetVertexSet(*child, 0).foreach_vertex([&](vid_t vertex) {
    if (multiple) return;
    size_t parents = 0;
    if (childView)
      for (auto parent : childView->get_edges(vertex)) {
        (void) parent;
        if (++parents > 1) { multiple = true; return; }
      }
    if (rootView)
      for (auto parent : rootView->get_edges(vertex)) {
        (void) parent;
        if (++parents > 1) { multiple = true; return; }
      }
  });
  return multiple;
}

void RegisterFillIndexMaintainers(const catalog::Catalog& catalog,
                                  const Schema& schema,
                                  PropertyGraph& graph,
                                  transaction::Transaction* txn,
                                  FillIndexMaintenanceRegistry& registry,
                                  size_t max_maintenance_workers,
                                  IGraphPlanner* planner) {
  // Explicit opt-in for static-data performance experiments. Materialized
  // values and rewrite catalog entries are retained, but subsequent writes
  // will NOT incrementally maintain them. Leave disabled in normal operation.
  const char* skip =
      neug::fill::env(neug::fill::Flag::BenchmarkSkipFillMaintainers);
  if (skip != nullptr && std::string(skip) == "1") {
    LOG(INFO) << "NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS=1: "
                 "skipping maintenance registration; static-data benchmark only";
    return;
  }
  auto entries = catalog.getExtendedIndexEntries(txn);
  std::unordered_set<std::string> catalogIndexNames;
  for (const auto& entry : entries) {
    if (const auto* indexEntry =
            entry->ptrCast<catalog::IndexCatalogEntry>()) {
      catalogIndexNames.insert(indexEntry->getName());
    }
  }

  auto indexFamily = [&](const std::string& indexName) {
    const auto suffixPos = indexName.rfind('_');
    if (suffixPos == std::string::npos || suffixPos + 1 == indexName.size()) {
      return std::pair{indexName, uint64_t{0}};
    }
    const auto suffix = indexName.substr(suffixPos + 1);
    if (!std::all_of(suffix.begin(), suffix.end(), [](unsigned char c) {
          return std::isdigit(c);
        })) {
      return std::pair{indexName, uint64_t{0}};
    }
    const auto baseName = indexName.substr(0, suffixPos);
    if (!catalogIndexNames.contains(baseName)) {
      return std::pair{indexName, uint64_t{0}};
    }
    return std::pair{baseName, static_cast<uint64_t>(std::stoull(suffix))};
  };

  // Equivalent FILL statements share a base name and receive numeric suffixes.
  // Only the latest catalog generation should maintain the same target.
  std::unordered_map<std::string, std::pair<uint64_t, std::string>> latest;
  for (const auto& indexName : catalogIndexNames) {
    auto [family, generation] = indexFamily(indexName);
    auto [it, inserted] =
        latest.try_emplace(family, generation, indexName);
    if (!inserted && generation > it->second.first) {
      it->second = {generation, indexName};
    }
  }

  int newCount = 0, skipCount = 0;
  for (auto& entry : entries) {
    auto* indexEntry = entry->ptrCast<catalog::IndexCatalogEntry>();
    if (indexEntry == nullptr)
      continue;

    // Skip already-registered indexes (incremental refresh).
    const auto& indexName = indexEntry->getName();
    if (registry.IsIndexRegistered(indexName)) {
      skipCount++;
      continue;
    }

    // A BUILDING entry was created at bind time but its materialization never
    // completed (in-flight or failed statement). Only READY entries receive
    // incremental maintenance; interrupted builds are dropped on reopen.
    if (catalog.isExtendedIndexBuilding(indexName)) {
      LOG(WARNING) << "Skipping BUILDING FILL index " << indexName
                   << ": materialization has not completed";
      skipCount++;
      continue;
    }

    auto& auxInfo =
        indexEntry->getAuxInfoUnsafe().cast<catalog::FillIndexAuxInfo>();
    if (auxInfo.usesWorkloadCompatibility() &&
        latest.at(indexFamily(indexName).first).second != indexName) {
      skipCount++;
      continue;
    }

    if (auxInfo.isStagedPipeline()) {
      StagedFillDependencies dependencies;
      for (const auto& node : auxInfo.getPatternIR().nodesInfo)
        for (auto tableID : node.nodeLabels)
          dependencies.vertex_labels.insert(resolveVertexLabel(tableID, catalog, txn, schema));
      const auto edgeTable = [&](common::table_id_t tableID) {
        const auto& entry = catalog.getTableCatalogEntry(txn, tableID)
                                ->cast<catalog::RelTableCatalogEntry>();
        return EdgeTableSubscription{
            resolveEdgeLabel(tableID, catalog, txn, schema),
            resolveVertexLabel(entry.getSrcTableID(), catalog, txn, schema),
            resolveVertexLabel(entry.getDstTableID(), catalog, txn, schema)};
      };
      for (const auto& rel : auxInfo.getPatternIR().relsInfo)
        for (auto tableID : rel.relLabels) {
          const auto table = edgeTable(tableID);
          if (std::find(dependencies.edge_tables.begin(), dependencies.edge_tables.end(), table) == dependencies.edge_tables.end())
            dependencies.edge_tables.push_back(table);
        }
      for (const auto& [tableID, property] : auxInfo.getStagedSourceProperties()) {
        const auto* table = catalog.getTableCatalogEntry(txn, tableID);
        if (table->getType() == catalog::CatalogEntryType::NODE_TABLE_ENTRY) {
          const auto label = resolveVertexLabel(tableID, catalog, txn, schema);
          const auto names = schema.get_vertex_property_names(label);
          const auto found = std::find(names.begin(), names.end(), property);
          // Primary keys are immutable; topology guards protect their domain.
          if (found != names.end()) dependencies.vertex_properties.emplace_back(label, std::distance(names.begin(), found));
        } else {
          const auto edge = edgeTable(tableID);
          const auto names = schema.get_edge_property_names(edge.src_label, edge.dst_label, edge.edge_label);
          const auto found = std::find(names.begin(), names.end(), property);
          if (found != names.end()) dependencies.edge_properties.emplace_back(edge, std::distance(names.begin(), found));
        }
      }
      registry.RegisterStaged(indexName, std::move(dependencies));
      registry.MarkIndexRegistered(indexName);
      newCount++;
      continue;
    }

    // Older workload catalogs stored EXISTS only as a textual rewrite
    // template. They lack both dependency subscriptions and before/after
    // witness semantics. Do not let the compatibility catch below silently
    // expose such a READY view without a maintainer after upgrading.
    auto hasExistsSyntax = [](const std::string& text) {
      char quote = 0;
      for (size_t i = 0; i < text.size(); ++i) {
        const char c = text[i];
        if (quote != 0) {
          if (c == '\\')
            ++i;
          else if (c == quote)
            quote = 0;
          continue;
        }
        if (c == '\'' || c == '"' || c == '`') {
          quote = c;
          continue;
        }
        if (i > 0 && (std::isalnum(static_cast<unsigned char>(text[i - 1])) ||
                      text[i - 1] == '_'))
          continue;
        const std::string keyword = "EXISTS";
        if (i + keyword.size() > text.size())
          continue;
        bool matches = true;
        for (size_t k = 0; k < keyword.size(); ++k)
          matches &= std::toupper(static_cast<unsigned char>(text[i + k])) == keyword[k];
        size_t after = i + keyword.size();
        while (after < text.size() && std::isspace(static_cast<unsigned char>(text[after])))
          ++after;
        if (matches && after < text.size() && text[after] == '{')
          return true;
      }
      return false;
    };
    if (auxInfo.usesWorkloadCompatibility() &&
        auxInfo.getExistsPredicates().empty() &&
        (hasExistsSyntax(auxInfo.getSourceQuery()) ||
         std::any_of(auxInfo.getPredicateTemplates().begin(),
                     auxInfo.getPredicateTemplates().end(), hasExistsSyntax))) {
      THROW_RUNTIME_ERROR(
          "Cannot register legacy READY FILL index '" + indexName +
          "': its correlated EXISTS dependency metadata is missing. "
          "Rebuild the definition from source data with this version; "
          "remove the old index with the previous version first if the "
          "legacy catalog cannot open.");
    }

    try {
      std::unique_ptr<catalog::IndexAuxInfo> fallback;
      const auto* selected = &auxInfo;
      const bool schemaUnique = VariadicParentIsSchemaUnique(
          auxInfo, catalog, txn);
      const bool nonForest = schemaUnique && HasMultipleVariadicParents(
          auxInfo, catalog, txn, schema, graph);
      if (auxInfo.isVariadicRelIndex() &&
          registry.RememberNonForestTarget(
              schema.get_edge_label_id(auxInfo.getTableName()),
              !schemaUnique || nonForest)) {
        if (!auxInfo.requiresSourceRecompute()) {
          // Older catalogs may predate the declaration-time schema check.
          fallback = auxInfo.copy();
          auto* source = static_cast<catalog::FillIndexAuxInfo*>(fallback.get());
          source->setAggregateNumericContract(
              catalog::FillAggregateNumericContract::SOURCE_QUERY_RECOMPUTE);
          selected = source;
        }
        LOG(INFO) << "Recursive FILL " << indexName
                  << " uses source-query maintenance: "
                  << (nonForest ? "existing multiple parents"
                                : "no schema-wide single-parent guarantee");
      }
      auto maintainer = std::make_shared<PatternMaterializedIndex>(
          *selected, schema, catalog, txn, max_maintenance_workers, &registry,
          planner);
      registry.Register(
          indexName, maintainer,
          std::pair<uint64_t, uint64_t>{indexEntry->getOID(),
                                       indexEntry->getTimestamp()});
      registry.MarkIndexRegistered(indexName);
      newCount++;
    } catch (const std::exception& e) {
      // A READY entry can be read explicitly as ordinary graph data. Leaving
      // it unmaintained would therefore expose stale values even when the
      // optimizer declines to use it. Reject opening/refreshing this catalog
      // instead of silently dropping its maintenance subscription.
      THROW_RUNTIME_ERROR(
          "Cannot register READY FILL index '" + indexName + "' on '" +
          auxInfo.getTableName() + "': " + std::string(e.what()) +
          ". Rebuild or migrate this definition before using the catalog. "
          "For a legacy database that cannot open, export its source data or "
          "remove the unsupported index with the previous compatible version "
          "before upgrading.");
    }
  }
  if (newCount > 0) {
    LOG(INFO) << "RegisterFillIndexMaintainers: new=" << newCount
              << " skipped=" << skipCount
              << " totalCatalogEntries=" << entries.size();
  } else {
    VLOG(10) << "RegisterFillIndexMaintainers: new=" << newCount
             << " skipped=" << skipCount
             << " totalCatalogEntries=" << entries.size();
  }
}
namespace {



PatternIR initializationIdentityPattern(PatternIR pattern) {
  // These lookup maps are derived from the ordered node/rel vectors, and the
  // matched fields are rewrite scratch state. Their unordered serialization
  // can change after a catalog round trip without a definition change.
  pattern.nodeUniqNameToPos.clear();
  pattern.relUniqueNameToPos.clear();
  pattern.matchedNodeStarts.clear();
  for (auto& node : pattern.nodesInfo) {
    node.matchedIdx = UINT64_MAX;
    std::sort(node.nodeLabels.begin(), node.nodeLabels.end());
    for (auto* adjacent : {&node.outgoing, &node.incoming, &node.undirected})
      for (auto& edge : *adjacent)
        std::sort(edge.edgeLabels.begin(), edge.edgeLabels.end());
  }
  for (auto& rel : pattern.relsInfo) {
    rel.matchedIdx = UINT64_MAX;
    std::sort(rel.relLabels.begin(), rel.relLabels.end());
  }
  return pattern;
}

// Capture exact identity bytes while the original schema is still in force.
// Never hash counts or serialize schema YAML: YAML omits physical slots and
// declared defaults. No graph data is read here. Only the caller's pure-DDL
// barrier can establish that a clean initialization remains data-current.
std::optional<std::string> sourceInitializationIdentity(
    const FillIndexAuxInfo& aux, const PatternIR& sourcePattern,
    const Schema& schema, const catalog::Catalog& catalog,
    transaction::Transaction* txn, bool nodeTarget, label_t target) {
  if (sourcePattern.nodesInfo.empty())
    return std::nullopt;
  std::set<label_t> vertices;
  std::set<label_t> edges;
  for (const auto& node : sourcePattern.nodesInfo) {
    // An unresolved domain is not an empty dependency set. The fresh bound
    // pattern expands union/unlabelled/OPTIONAL domains; compare all members.
    if (node.nodeLabels.empty())
      return std::nullopt;
    for (const auto table : node.nodeLabels) {
      if (!catalog.containsTable(txn, table, true) ||
          catalog.getTableCatalogEntry(txn, table)->getType() !=
              catalog::CatalogEntryType::NODE_TABLE_ENTRY)
        return std::nullopt;
      vertices.insert(resolveVertexLabel(table, catalog, txn, schema));
    }
  }
  for (const auto& rel : sourcePattern.relsInfo) {
    if (rel.relLabels.empty())
      return std::nullopt;
    for (const auto table : rel.relLabels) {
      if (!catalog.containsTable(txn, table, true) ||
          catalog.getTableCatalogEntry(txn, table)->getType() !=
              catalog::CatalogEntryType::REL_TABLE_ENTRY)
        return std::nullopt;  // Unknown/group metadata retains full refresh.
      edges.insert(resolveEdgeLabel(table, catalog, txn, schema));
    }
  }
  if (nodeTarget)
    vertices.insert(target);
  else
    edges.insert(target);

  // Include every physical triplet of each source/target label, including
  // recursive interior endpoints outside the named PatternIR nodes. This is
  // deliberately stricter than the currently feasible endpoint pairs.
  std::set<uint32_t> triplets;
  std::set<label_t> foundEdges;
  for (const auto& [key, unused] : schema.get_all_edge_schemas()) {
    const auto [src, dst, edge] = schema.parse_edge_label(key);
    if (!edges.contains(edge))
      continue;
    triplets.insert(key);
    foundEdges.insert(edge);
    vertices.insert(src);
    vertices.insert(dst);
  }
  if (foundEdges != edges)
    return std::nullopt;
  for (const auto label : vertices)
    if (!schema.vertex_label_valid(label))
      return std::nullopt;

  // aux.copy() shares rewriteReady with the live catalog. Use the persisted
  // representation to make an independent copy before excluding that dynamic
  // verdict from the definition identity. The source/AST/keys/recursive bounds
  // and numeric maintenance contract remain byte-exact, including table IDs.
  const auto original = aux.serialize();
  std::unique_ptr<FillIndexAuxInfo> definition(FillIndexAuxInfo::deserialize(
      std::make_unique<common::BufferReader>(original->getBlobData(),
                                             original->getSize())));
  definition->setRewriteReady(false);
  definition->getPatternIR() =
      initializationIdentityPattern(definition->getPatternIR());
  const auto definitionBytes = definition->serialize();
  auto patternBytes = std::make_shared<common::BufferedSerializer>();
  common::Serializer writer(patternBytes);
  initializationIdentityPattern(sourcePattern).serialize(writer, true);

  InArchive identity;
  identity << std::string("pure-schema-clean-source-v1")
           << std::string(
                  reinterpret_cast<const char*>(definitionBytes->getBlobData()),
                  definitionBytes->getSize())
           << std::string(
                  reinterpret_cast<const char*>(patternBytes->getBlobData()),
                  patternBytes->getSize())
           // New NODE tables can renumber compiler REL table IDs. First
           // implementation does not attempt to prove such remappings safe.
           << schema.vertex_label_frontier() << nodeTarget << target
           << static_cast<uint64_t>(vertices.size());
  for (const auto label : vertices)
    identity << label << *schema.get_vertex_schema(label);
  identity << static_cast<uint64_t>(triplets.size());
  for (const auto key : triplets) {
    const auto [src, dst, edge] = schema.parse_edge_label(key);
    identity << key << schema.edge_label_valid(edge)
             << schema.edge_triplet_valid(src, dst, edge)
             << *schema.get_edge_schema(src, dst, edge);
  }
  return std::string(identity.GetBuffer(), identity.GetSize());
}
}  // namespace


bool PatternMaterializedIndex::OwnsVertexProperty(const Schema& schema,
                                                  label_t label,
                                                  int property) const {
  if (source_runtime_) {
    const auto& r = *source_runtime_;
    if (!r.node || r.target != label)
      return false;
    for (const auto& name : r.columns)
      if (schema.get_vertex_schema(label)->get_property_index(name) == property)
        return true;
    return false;
  }
  if (fill_type_ != static_cast<uint8_t>(FillEntryType::NODE) ||
      anchor_label_ != label)
    return false;
  return std::any_of(
      aggregate_columns_.begin(), aggregate_columns_.end(),
      [&](const auto& column) { return column.targetPropId == property; });
}
bool PatternMaterializedIndex::OwnsEdgeProperty(const Schema& schema,
                                                label_t source,
                                                label_t destination,
                                                label_t edge,
                                                int property) const {
  if (source_runtime_) {
    const auto& r = *source_runtime_;
    if (r.node || r.target != edge ||
        std::find(r.pairs.begin(), r.pairs.end(),
                  std::pair{source, destination}) == r.pairs.end())
      return false;
    for (const auto& name : r.columns)
      if (schema.get_edge_schema(source, destination, edge)
              ->get_property_index(name) == property)
        return true;
    return false;
  }
  if (fill_type_ != static_cast<uint8_t>(FillEntryType::REL) ||
      !produced_edge_label_ || *produced_edge_label_ != edge)
    return false;
  if ((anchor_src_label_ != source || anchor_dst_label_ != destination) &&
      std::find(anchor_label_pairs_.begin(), anchor_label_pairs_.end(),
                std::pair{source, destination}) == anchor_label_pairs_.end())
    return false;
  return std::any_of(
      aggregate_columns_.begin(), aggregate_columns_.end(),
      [&](const auto& column) { return column.targetPropId == property; });
}

PatternMaterializedIndex::~PatternMaterializedIndex() = default;
namespace {



bool IsExactHalfIntegerAst(const ::common::Expression& expression) {
  if (expression.operators_size() != 1) return false;
  const auto& operation = expression.operators(0);
  if (operation.has_const_()) {
    const auto& value = operation.const_();
    if (!value.has_f64()) return false;
    return value.f64() == 0 || value.f64() == 0.5 || value.f64() == 1;
  }
  if (!operation.has_case_()) return false;
  for (const auto& branch : operation.case_().when_then_expressions())
    if (!IsExactHalfIntegerAst(branch.then_result_expression())) return false;
  return IsExactHalfIntegerAst(operation.case_().else_result_expression());
}
}  // namespace



// ---------------------------------------------------------------------------
// Construction — merge PatternIRs, resolve labels, parse columns, plan
// ---------------------------------------------------------------------------

PatternMaterializedIndex::PatternMaterializedIndex(
    const FillIndexAuxInfo& aux, const Schema& schema,
    const catalog::Catalog& catalog, transaction::Transaction* txn,
    size_t max_maintenance_workers,
    FillIndexMaintenanceRegistry* fill_registry, IGraphPlanner* planner)
    : max_maintenance_workers_(std::max<size_t>(1, max_maintenance_workers)),
      fill_registry_(fill_registry) {
  for (const auto& predicate : aux.getPredicateTemplates()) {
    if (!aux.requiresSourceRecompute() && predicate.starts_with("@distinct-fill-v1:")) {
      THROW_RUNTIME_ERROR(
          "DISTINCT aggregate FILL requires explicit rebuilding; "
          "incremental DISTINCT maintenance is unsupported.");
    }
  }
  fill_type_ = static_cast<uint8_t>(aux.getFillType());
  if (aux.getFillType() == FillEntryType::REL &&
      !aux.requiresSourceRecompute() && !aux.getSourceQuery().empty()) {
    if (auto* capable = dynamic_cast<GOptPlanner*>(planner)) {
      try {
        simple_two_hop_derived_rel_source_ =
            capable->materializedSourceDependencies(aux.getSourceQuery(), 2)
                .simpleTwoHopDerivedRel;
      } catch (const std::exception&) {
        simple_two_hop_derived_rel_source_ = false;
      }
    }
  }
  row_count_column_ = aux.getRowCountColumn();
  NEUG_ASSERT(fill_type_ == static_cast<uint8_t>(FillEntryType::NODE) ||
              fill_type_ == static_cast<uint8_t>(FillEntryType::REL));
  if (fill_type_ == static_cast<uint8_t>(FillEntryType::REL)) {
    produced_edge_label_ = schema.get_edge_label_id(aux.getTableName());
  }
  // A recursive REL FILL whose base relation is not a reply tree (audit A6:
  // e.g. a same-label relation with cycles) has no specialized maintainer.
  // Maintain it from its source query, as a source-recompute FILL: affected
  // keys are recomputed, so a pair with another derivation survives a delete.
  std::string replyTreeShapeError;
  if (aux.isVariadicRelIndex()) {
    replyTreeShapeError =
        detail::VariadicRelStrategy::ReplyTreeShapeError(aux, schema, catalog, txn);
    if (!replyTreeShapeError.empty())
      LOG(INFO) << "FILL_MAINTENANCE_FALLBACK table=" << aux.getTableName()
                << " reason=recursive_rel_not_reply_tree (" << replyTreeShapeError
                << ") route=source_recompute";
  }
  if (aux.requiresSourceRecompute() || !replyTreeShapeError.empty()) {
    if (!planner || aux.getSourceQuery().empty())
      THROW_RUNTIME_ERROR(
          "FILL source-query maintenance requires a persisted definition and "
          "planner");
    source_runtime_ = std::make_unique<SourceRuntime>();
    auto& runtime = *source_runtime_;
    runtime.rewriteState = aux.getRewriteState();
    runtime.endpointSetState = aux.getEndpointSetState();
    runtime.node = aux.getFillType() == FillEntryType::NODE;
    runtime.columns = aux.getTargetColumns();
    runtime.source = aux.getSourceQuery();
    runtime.source.erase(
        std::remove_if(
            runtime.source.begin(), runtime.source.end(),
            [](unsigned char c) { return std::isspace(c) || c == '`'; }),
        runtime.source.end());
    std::transform(runtime.source.begin(), runtime.source.end(),
                   runtime.source.begin(),
                   [](unsigned char c) { return std::toupper(c); });
    runtime.target = runtime.node
                         ? schema.get_vertex_label_id(aux.getTableName())
                         : schema.get_edge_label_id(aux.getTableName());
    runtime.derived = !runtime.node;
    target_name_ = aux.getTableName()+"(";
    bool first_target=true;
    for(const auto& column:runtime.columns) {
      if(column.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) continue;
      if(!first_target) target_name_+=",";
      target_name_+=column;first_target=false;
    }
    target_name_+=")";
    auto* sourcePlanner = dynamic_cast<GOptPlanner*>(planner);
    if (!sourcePlanner)
      THROW_RUNTIME_ERROR(
          "Keyed source maintenance requires a capable graph planner");
    auto dependencies = sourcePlanner->materializedSourceDependencies(
        aux.getSourceQuery(), runtime.node ? 1 : 2);
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "SourceCountProof target=" << target_name_
                << " filtered=" << bool(dependencies.filteredNodeCount)
                << " columns=" << runtime.columns.size();
    pattern_ir_ = std::move(dependencies.pattern);
    runtime.readProperties = std::move(dependencies.properties);
    runtime.anchor = dependencies.keys.at(0);
    for (const auto& node : pattern_ir_.nodesInfo) {
      for (auto label : resolveAllNodeLabels(node, catalog, txn, schema)) {
        const auto& names = schema.get_vertex_property_names(label);
        for (size_t i = 0; i < names.size(); ++i) {
          if (runtime.node && label == runtime.target &&
              std::find(runtime.columns.begin(), runtime.columns.end(),
                        names[i]) != runtime.columns.end())
            continue;
          if (runtime.references(names[i]))
            runtime.vertexProperties.emplace_back(
                label,
                schema.get_vertex_schema(label)->get_property_index(names[i]));
        }
      }
    }
    for (const auto& rel : pattern_ir_.relsInfo) {
      for (const auto tableId : rel.relLabels) {
        const auto edge = resolveEdgeLabel(tableId, catalog, txn, schema);
        if (!runtime.node && edge == runtime.target)
          runtime.derived = false;
        watched_edge_labels_.insert(edge);
        for (const auto& [key, unused] : schema.get_all_edge_schemas()) {
          auto [src, dst, label] = schema.parse_edge_label(key);
          if (label == edge)
            watched_edge_tables_.push_back({label, src, dst});
        }
      }
    }
    if (!runtime.node) {
      const auto sources = resolveAllNodeLabels(
          pattern_ir_.nodesInfo.at(dependencies.keys.at(0)), catalog, txn,
          schema);
      const auto destinations = resolveAllNodeLabels(
          pattern_ir_.nodesInfo.at(dependencies.keys.at(1)), catalog, txn,
          schema);
      for (const auto& [key, unused] : schema.get_all_edge_schemas()) {
        auto [src, dst, label] = schema.parse_edge_label(key);
        if (label == runtime.target &&
            std::find(sources.begin(), sources.end(), src) != sources.end() &&
            std::find(destinations.begin(), destinations.end(), dst) !=
                destinations.end())
          runtime.pairs.emplace_back(src, dst);
      }
    }
    if (runtime.derived)
      target_name_ = aux.getTableName() + "()";
    for (const auto& node : pattern_ir_.nodesInfo) {
      auto labels = resolveAllNodeLabels(node, catalog, txn, schema);
      runtime.nodeLabels.emplace_back(labels.begin(), labels.end());
    }
    runtime.hopTables.resize(pattern_ir_.relsInfo.size());
    for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
      std::set<label_t> labels;
      for (auto id : pattern_ir_.relsInfo[i].relLabels)
        labels.insert(resolveEdgeLabel(id, catalog, txn, schema));
      for (const auto& [key, unused] : schema.get_all_edge_schemas()) {
        auto [src, dst, edge] = schema.parse_edge_label(key);
        if (labels.count(edge))
          runtime.hopTables[i].push_back({edge, src, dst});
      }
    }
    if (runtime.node && dependencies.directNodeExtremum &&
        !row_count_column_.empty() && runtime.columns.size() == 2 &&
        (runtime.hopTables.size() == 1 || runtime.hopTables.size() == 2) &&
        std::all_of(runtime.hopTables.begin(), runtime.hopTables.end(),
                    [](const auto& tables) { return tables.size() == 1; })) {
      const auto& proof = *dependencies.directNodeExtremum;
      size_t firstPos = 0, secondPos = 0;
      bool proven = !proof.middleNode && runtime.hopTables.size() == 1;
      if (proof.middleNode && runtime.hopTables.size() == 2) {
        for (size_t i = 0; i < 2; ++i) {
          const auto& first = pattern_ir_.relsInfo[i];
          const auto& second = pattern_ir_.relsInfo[1 - i];
          if (first.srcNodeIdx == runtime.anchor &&
              first.dstNodeIdx == *proof.middleNode &&
              second.srcNodeIdx == *proof.middleNode &&
              second.dstNodeIdx == proof.valueNode &&
              first.edgeType == common::EdgeType::OUTGOING &&
              second.edgeType == common::EdgeType::OUTGOING) {
            firstPos = i;
            secondPos = 1 - i;
            proven = true;
            break;
          }
        }
      }
      if (proven) {
      const auto& table = runtime.hopTables[firstPos].front();
      const auto& rel = pattern_ir_.relsInfo[firstPos];
      const auto* second = proof.middleNode
          ? &runtime.hopTables[secondPos].front() : nullptr;
      const auto physicalSource = rel.edgeType == common::EdgeType::OUTGOING
          ? rel.srcNodeIdx : rel.dstNodeIdx;
      const bool anchorIsSource = physicalSource == runtime.anchor;
      const auto valueLabel = second ? second->dst_label
          : anchorIsSource ? table.dst_label : table.src_label;
      const auto anchorLabel = anchorIsSource ? table.src_label : table.dst_label;
      const auto visible = runtime.columns[0] == row_count_column_
          ? runtime.columns[1] : runtime.columns[0];
      const auto targetSchema = schema.get_vertex_schema(runtime.target);
      const auto targetProperty = targetSchema->get_property_index(visible);
      const auto presenceProperty = targetSchema->get_property_index(row_count_column_);
      const auto& valueTable = proof.valueOnEdge && second ? *second : table;
      const auto valueProperty = proof.valueOnEdge
          ? schema.get_edge_schema(valueTable.src_label, valueTable.dst_label,
                                   valueTable.edge_label)->get_property_index(proof.property)
          : schema.get_vertex_schema(valueLabel)->get_property_index(proof.property);
      const auto targetType = targetProperty >= 0
          ? schema.get_vertex_properties_id(runtime.target).at(targetProperty)
          : DataTypeId::kEmpty;
      const auto valueType = valueProperty >= 0
          ? proof.valueOnEdge
          ? schema.get_edge_properties_id(valueTable.src_label, valueTable.dst_label,
                                          valueTable.edge_label).at(valueProperty)
              : schema.get_vertex_properties_id(valueLabel).at(valueProperty)
          : DataTypeId::kEmpty;
      if (anchorLabel == runtime.target &&
          (!second || (anchorIsSource && table.dst_label == second->src_label &&
              runtime.nodeLabels.at(*proof.middleNode).size() == 1 &&
              runtime.nodeLabels.at(*proof.middleNode).contains(table.dst_label))) &&
          runtime.nodeLabels.at(proof.valueNode).size() == 1 &&
          runtime.nodeLabels.at(proof.valueNode).contains(valueLabel) &&
          runtime.columns[0] != runtime.columns[1] &&
          proof.valueNode != runtime.anchor && targetProperty >= 0 &&
          presenceProperty >= 0 && valueProperty >= 0 &&
          targetType == valueType &&
          (valueType == DataTypeId::kInt32 || valueType == DataTypeId::kInt64 ||
           valueType == DataTypeId::kUInt32 || valueType == DataTypeId::kUInt64 ||
           valueType == DataTypeId::kFloat || valueType == DataTypeId::kDouble) &&
          schema.get_vertex_properties_id(runtime.target).at(presenceProperty) == DataTypeId::kInt64 &&
          valueType != DataTypeId::kEmpty)
        runtime.directNodeExtremum = SourceRuntime::DirectNodeExtremum{
            table.edge_label, table.src_label, table.dst_label, valueLabel,
            anchorIsSource, proof.minimum, valueType, valueProperty, targetProperty,
            presenceProperty, {}};
      if (second && runtime.directNodeExtremum)
        runtime.directNodeExtremum->secondHop =
            SourceRuntime::DirectNodeExtremum::Hop{
                second->edge_label, second->src_label, second->dst_label};
      if (runtime.directNodeExtremum)
        runtime.directNodeExtremum->valueOnEdge = proof.valueOnEdge;
      }
    }
    if (dependencies.pairGapCountMin && !runtime.node &&
        !runtime.derived && runtime.pairs.size() == 1 &&
        runtime.hopTables.size() == 3) {
      const auto& gap = *dependencies.pairGapCountMin;
      try {
        const auto [person, otherPerson] = runtime.pairs.front();
        const auto knows = runtime.target;
        if (person != otherPerson ||
            runtime.hopTables.at(gap.carrierRel).size() != 1 ||
            runtime.hopTables.at(gap.sideRels[0]).size() != 1 ||
            runtime.hopTables.at(gap.sideRels[1]).size() != 1)
          THROW_RUNTIME_ERROR("Study pair physical path is ambiguous");
        const auto& first = runtime.hopTables[gap.carrierRel].front();
        const auto& left = runtime.hopTables[gap.sideRels[0]].front();
        const auto& right = runtime.hopTables[gap.sideRels[1]].front();
        if (first.edge_label != knows || first.src_label != person ||
            first.dst_label != person || left != right ||
            left.src_label != person || left.dst_label == person ||
            left.edge_label == knows)
          THROW_RUNTIME_ERROR("Study pair physical path does not match its proof");
        const auto university = left.dst_label;
        const auto study = left.edge_label;
        const auto targetSchema = schema.get_edge_schema(person, person, knows);
        const auto studySchema = schema.get_edge_schema(person, university, study);
        if (!targetSchema || !studySchema)
          THROW_RUNTIME_ERROR("Study pair physical edge table is missing");
        const auto targetTypes = schema.get_edge_properties_id(person, person, knows);
        const auto studyTypes = schema.get_edge_properties_id(person, university, study);
        // Visible target columns follow the result columns after the keys.
        std::vector<std::string> visible;
        for (const auto& column : runtime.columns)
          if (column != row_count_column_) visible.push_back(column);
        bool columnsValid = visible.size() == 2;
        const int countProperty = columnsValid
            ? targetSchema->get_property_index(visible.at(gap.countOutput - 2)) : -1;
        const int minProperty = columnsValid
            ? targetSchema->get_property_index(visible.at(gap.minOutput - 2)) : -1;
        columnsValid &= countProperty >= 0 && minProperty >= 0 &&
            targetTypes.at(countProperty) == DataTypeId::kInt64 &&
            targetTypes.at(minProperty) == DataTypeId::kDouble;
        int yearProperty = studySchema->get_property_index(gap.property);
        if (yearProperty >= 0 && studyTypes.at(yearProperty) != DataTypeId::kInt32 &&
            studyTypes.at(yearProperty) != DataTypeId::kInt64)
          yearProperty = -1;
        const auto rowProperty = row_count_column_.empty() ? -1 :
            targetSchema->get_property_index(row_count_column_);
        if (rowProperty >= 0)
          columnsValid &= std::find(runtime.columns.begin(), runtime.columns.end(),
                                    row_count_column_) != runtime.columns.end();
        if (columnsValid && countProperty >= 0 && minProperty >= 0 &&
            yearProperty >= 0 &&
            (rowProperty < 0 || targetTypes.at(rowProperty) == DataTypeId::kInt64))
          runtime.studyPairCountMin = SourceRuntime::StudyPairCountMin{
              person, university, knows, study, yearProperty, countProperty,
              minProperty, rowProperty, {}};
      } catch (const std::exception&) {
        // An incompatible physical schema retains source-query maintenance.
      }
      LOG(INFO) << "StudyPairCountMinProof target=" << target_name_
                << " eligible=" << bool(runtime.studyPairCountMin);
    }
    if (dependencies.endpointPairJoin && runtime.derived &&
        runtime.pairs.size() == 1 &&
        !neug::fill::env(neug::fill::Flag::DisableEndpointPairJoin)) {
      const auto& join = *dependencies.endpointPairJoin;
      using Join = SourceRuntime::EndpointPairJoin;
      Join state;
      std::tie(state.source, state.destination) = runtime.pairs.front();
      bool valid = runtime.nodeLabels[dependencies.keys[0]] == std::set<label_t>{state.source} &&
          runtime.nodeLabels[dependencies.keys[1]] == std::set<label_t>{state.destination};
      // Exactly one physical table can carry each pattern relationship.
      auto table = [&](size_t rel) -> std::optional<Join::Hop> {
        const auto& info = pattern_ir_.relsInfo[rel];
        const auto source = info.edgeType == common::EdgeType::OUTGOING ? info.srcNodeIdx : info.dstNodeIdx;
        const auto destination = info.edgeType == common::EdgeType::OUTGOING ? info.dstNodeIdx : info.srcNodeIdx;
        std::optional<Join::Hop> found;
        for (const auto& candidate : runtime.hopTables[rel]) {
          if (!runtime.nodeLabels[source].count(candidate.src_label) ||
              !runtime.nodeLabels[destination].count(candidate.dst_label))
            continue;
          if (found) return std::nullopt;
          found = Join::Hop{candidate.edge_label, candidate.src_label, candidate.dst_label, true};
        }
        return found;
      };
      const auto joinTable = table(join.rel);
      valid &= joinTable && joinTable->source == state.source &&
          joinTable->destination == state.destination;
      if (joinTable) state.edge = joinTable->edge;
      auto same = [](const Join::Hop& a, const Join::Hop& b) {
        return std::tie(a.edge, a.source, a.destination) == std::tie(b.edge, b.source, b.destination);
      };
      for (size_t side = 0; valid && side < 2; ++side) {
        for (const auto& hop : join.chains[side]) {
          auto physical = table(hop.rel);
          if (!physical) { valid = false; break; }
          physical->forward = hop.forward;
          // A change of one table must not also move the walk back to its key
          // or the joining relationship read from the same snapshot.
          valid &= !same(*physical, *joinTable);
          for (const auto& previous : state.chains[side]) valid &= !same(previous, *physical);
          state.chains[side].push_back(*physical);
        }
        if (!valid) break;
        const auto& last = state.chains[side].back();
        state.ends[side] = last.forward ? last.destination : last.source;
        valid &= runtime.nodeLabels[join.ends[side]].count(state.ends[side]) == 1;
        state.endProperties[side] = join.endProperties[side];
        const auto vertex = schema.get_vertex_schema(state.ends[side]);
        valid &= vertex && vertex->get_property_index(join.endProperties[side]) >= 0;
      }
      if (valid) {
        const auto left = schema.get_vertex_schema(state.ends[0]);
        const auto right = schema.get_vertex_schema(state.ends[1]);
        valid &= left->property_types[left->get_property_index(state.endProperties[0])].id() ==
                 right->property_types[right->get_property_index(state.endProperties[1])].id();
      }
      if (valid) {
        state.values = join.values;
        const auto relation = schema.get_edge_schema(state.source, state.destination, state.edge);
        const auto target = schema.get_edge_schema(state.source, state.destination, runtime.target);
        std::vector<std::string> visible;
        // The same visible columns as the source refresh; the row count is 1
        // and any other state column keeps its default.
        for (const auto& column : runtime.columns)
          if (!column.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX) &&
              column != row_count_column_)
            visible.push_back(column);
        valid &= relation && target && visible.size() == state.values.size();
        for (size_t i = 0; valid && i < target->property_names.size(); ++i) {
          const auto& name = target->property_names[i];
          const auto position = std::find(visible.begin(), visible.end(), name);
          if (name == row_count_column_) {
            state.valueOf.push_back(-1);
            valid &= target->properties[i].id() == DataTypeId::kInt64;
          } else if (position != visible.end()) {
            const auto value = position - visible.begin();
            const auto property = relation->get_property_index(state.values[value]);
            state.valueOf.push_back(int(value));
            valid &= property >= 0 && relation->properties[property].id() == target->properties[i].id();
          } else {
            state.valueOf.push_back(-2);
          }
        }
      }
      if (valid) runtime.endpointPairJoin = std::move(state);
      LOG(INFO) << "EndpointPairJoinProof target=" << target_name_
                << " eligible=" << bool(runtime.endpointPairJoin);
    }
    std::optional<SparseWindowProof> sparseWindow;
    if (dependencies.windowedThreadSum && !runtime.node) {
      const auto& window = *dependencies.windowedThreadSum;
      const auto key = SingleLabel(runtime.nodeLabels.at(dependencies.keys.at(0)));
      const auto post = SingleLabel(runtime.nodeLabels.at(window.root));
      const auto forum = SingleLabel(runtime.nodeLabels.at(window.holder));
      const auto& messages = runtime.nodeLabels.at(window.messages[0]);
      const auto comment = post ? OtherMessageLabel(messages, *post) : std::nullopt;
      const auto creator = SingleEdgeLabel(runtime.hopTables.at(window.creatorRels[0]));
      const auto reply = SingleEdgeLabel(runtime.hopTables.at(window.replyRel));
      const auto container = SingleEdgeLabel(runtime.hopTables.at(window.containerRel));
      const auto carrier = SingleEdgeLabel(runtime.hopTables.at(window.carrierRel));
      if (key && SingleLabel(runtime.nodeLabels.at(dependencies.keys.at(1))) == key &&
          post && forum && comment &&
          runtime.nodeLabels.at(window.messages[1]) == messages && creator &&
          SingleEdgeLabel(runtime.hopTables.at(window.creatorRels[1])) == creator &&
          reply && SingleEdgeLabel(runtime.hopTables.at(window.rootReplyRel)) == reply &&
          container && carrier)
        sparseWindow = SparseWindowProof{
            schema.get_vertex_label_name(*key), schema.get_vertex_label_name(*forum),
            schema.get_vertex_label_name(*post), schema.get_vertex_label_name(*comment),
            schema.get_edge_label_name(*carrier), schema.get_edge_label_name(*creator),
            schema.get_edge_label_name(*reply), schema.get_edge_label_name(*container),
            window.dateProperty, window.from, window.through};
      if (!sparseWindow)
        LOG(INFO) << "SparseDateWindowProof target=" << target_name_
                  << " eligible=0 labels=0";
    }
    if (!runtime.node) {
      if (const auto& parsed = sparseWindow) {
        try {
          const auto forum = schema.get_vertex_label_id(parsed->forum);
          const auto post = schema.get_vertex_label_id(parsed->post);
          const auto comment = schema.get_vertex_label_id(parsed->comment);
          const auto person = schema.get_vertex_label_id(parsed->person);
          const auto container = schema.get_edge_label_id(parsed->container);
          const auto reply = schema.get_edge_label_id(parsed->reply);
          const auto creator = schema.get_edge_label_id(parsed->creator);
          const auto knows = schema.get_edge_label_id(parsed->knows);
          const auto dateProperty = schema.get_vertex_schema(forum)
              ->get_property_index(parsed->dateProperty);
          const auto from = DateTime(parsed->from).milli_second;
          const auto through = DateTime(parsed->through).milli_second;
          std::string valueProperty;
          for (const auto& name : runtime.columns)
            if (!name.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX))
              valueProperty = name;
          const auto sumProperty = schema.get_edge_schema(person, person, knows)
              ->get_property_index(valueProperty);
          const bool columnsValid = std::count_if(
              runtime.columns.begin(), runtime.columns.end(),
              [](const auto& name) {
                return !name.starts_with(
                    common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX);
              }) == 1 && !valueProperty.empty();
          if (runtime.target == knows && runtime.pairs ==
                  std::vector<std::pair<label_t, label_t>>{{person, person}} &&
              columnsValid && sumProperty >= 0 &&
              schema.get_edge_properties_id(person, person, knows)
                  .at(sumProperty) == DataTypeId::kDouble &&
              dateProperty >= 0 &&
              schema.get_vertex_properties_id(forum).at(dateProperty) == DataTypeId::kTimestampMs &&
              from <= through) {
            SourceRuntime::SparseDateWindow proof{forum, post, comment, person,
                                                   container, reply, creator,
                                                   from, through, parsed->dateProperty,
                                                   valueProperty, {}};
            bool hasContainer = false;
            for (const auto& [key, unused] : schema.get_all_edge_schemas()) {
              const auto [src, dst, label] = schema.parse_edge_label(key);
              if (label == reply) proof.replyTables.emplace_back(src, dst, label);
              if (src == forum && dst == post && label == container) hasContainer = true;
            }
            if (hasContainer && !proof.replyTables.empty() &&
                schema.has_edge_label(comment, person, creator) &&
                schema.has_edge_label(post, person, creator))
              runtime.sparseDateWindow = std::move(proof);
          }
        } catch (const std::exception& error) {
          if (FillMaintenanceProfileEnabled())
            LOG(INFO) << "SparseDateWindowGate error=" << error.what();
          // A missing table, incompatible date column or invalid cutoff keeps
          // the ordinary source maintenance path.
        }
      }
      LOG(INFO) << "SparseDateWindowProof target=" << target_name_
                << " eligible=" << bool(runtime.sparseDateWindow);
    }
    if (dependencies.filteredNodeCount && runtime.node &&
        runtime.nodeLabels[runtime.anchor] == std::set<label_t>{runtime.target}) {
      const auto& proof = *dependencies.filteredNodeCount;
      bool supported = true;
      size_t visibleColumns = 0;
      for (const auto& name : runtime.columns) {
        supported &= schema.get_vertex_properties_id(runtime.target).at(
            schema.get_vertex_schema(runtime.target)->get_property_index(name)) == DataTypeId::kInt64;
        if (name == row_count_column_) continue;
        supported &= !name.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX);
        runtime.filteredValueColumn = name;
        ++visibleColumns;
      }
      supported &= visibleColumns == 1;
      for (auto label : runtime.nodeLabels[proof.node]) {
        try {
          const auto property = schema.get_vertex_schema(label)->get_property_index(proof.property);
          supported &= property >= 0 && schema.get_vertex_properties_id(label).at(property) == DataTypeId::kTimestampMs;
        } catch (const std::exception&) { supported = false; }
      }
      if (supported) {
        runtime.filteredNodeCount = proof;
        runtime.filteredBefore = DateTime(proof.before).milli_second;
        if (proof.after) runtime.filteredAfter = DateTime(*proof.after).milli_second;
        runtime.filteredAfterInclusive = proof.afterInclusive;
      }
    }
    if (dependencies.filteredTwoHopCount && runtime.node &&
        runtime.nodeLabels[runtime.anchor] == std::set<label_t>{runtime.target}) {
      const auto& proof = *dependencies.filteredTwoHopCount;
      bool supported = proof.messageNode < runtime.nodeLabels.size() &&
          proof.tagNode < runtime.nodeLabels.size() &&
          proof.creatorRel < runtime.hopTables.size() &&
          proof.tagRel < runtime.hopTables.size() &&
          !runtime.nodeLabels[proof.messageNode].empty() &&
          !runtime.nodeLabels[proof.tagNode].empty();
      size_t visibleColumns = 0;
      for (const auto& name : runtime.columns) {
        const auto property = schema.get_vertex_schema(runtime.target)->get_property_index(name);
        supported &= schema.get_vertex_properties_id(runtime.target).at(property) == DataTypeId::kInt64;
        if (name == row_count_column_) continue;
        supported &= !name.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX);
        runtime.filteredValueColumn = name;
        ++visibleColumns;
      }
      supported &= visibleColumns == 1;
      if (supported) {
        for (auto label : runtime.nodeLabels[proof.messageNode]) {
          try {
            const auto property = schema.get_vertex_schema(label)->get_property_index(proof.timestampProperty);
            supported &= schema.get_vertex_properties_id(label).at(property) == DataTypeId::kTimestampMs;
          } catch (const std::exception&) { supported = false; }
        }
        for (auto label : runtime.nodeLabels[proof.tagNode]) {
          try {
            const auto property = schema.get_vertex_schema(label)->get_property_index(proof.tagProperty);
            supported &= schema.get_vertex_properties_id(label).at(property) == DataTypeId::kVarchar;
          } catch (const std::exception&) { supported = false; }
        }
      }
      if (supported) {
        const auto& creators = runtime.hopTables[proof.creatorRel];
        const auto& tags = runtime.hopTables[proof.tagRel];
        supported &= std::any_of(creators.begin(), creators.end(), [&](const auto& table) {
          return runtime.nodeLabels[proof.messageNode].contains(table.src_label) &&
                 table.dst_label == runtime.target;
        });
        supported &= std::any_of(tags.begin(), tags.end(), [&](const auto& table) {
          return runtime.nodeLabels[proof.messageNode].contains(table.src_label) &&
                 runtime.nodeLabels[proof.tagNode].contains(table.dst_label);
        });
      }
      if (supported) {
        runtime.filteredTwoHopCount = proof;
        runtime.filteredBefore = DateTime(proof.before).milli_second;
        if (proof.after) runtime.filteredAfter = DateTime(*proof.after).milli_second;
        runtime.filteredAfterInclusive = proof.afterInclusive;
      }
      if (FillMaintenanceProfileEnabled())
        LOG(INFO) << "FilteredTwoHopRuntime target=" << target_name_
                  << " supported=" << supported
                  << " value_columns=" << visibleColumns
                  << " message_labels=" << (proof.messageNode < runtime.nodeLabels.size()
                      ? runtime.nodeLabels[proof.messageNode].size() : 0)
                  << " tag_labels=" << (proof.tagNode < runtime.nodeLabels.size()
                      ? runtime.nodeLabels[proof.tagNode].size() : 0);
    }
    if (runtime.node && runtime.columns.size() >= 1 &&
        pattern_ir_.nodesInfo.size() == 3 && pattern_ir_.relsInfo.size() == 2) {
      std::optional<ReplyTreeCountProof> proof;
      if (const auto& tree = dependencies.replyTreeCount) {
        const auto person = SingleLabel(runtime.nodeLabels.at(runtime.anchor));
        const auto post = SingleLabel(runtime.nodeLabels.at(tree->root));
        const auto comment = post
            ? OtherMessageLabel(runtime.nodeLabels.at(tree->message), *post)
            : std::nullopt;
        const auto creator = SingleEdgeLabel(runtime.hopTables.at(tree->creatorRel));
        const auto reply = SingleEdgeLabel(runtime.hopTables.at(tree->replyRel));
        try {
          if (person && post && comment && creator && reply && *creator != *reply)
            proof = ReplyTreeCountProof{
                tree->lengthLimit, DateTime(tree->createdAfter).milli_second,
                tree->languages, tree->nonemptyContent,
                schema.get_vertex_label_name(*person),
                schema.get_vertex_label_name(*comment),
                schema.get_vertex_label_name(*post),
                schema.get_edge_label_name(*creator),
                schema.get_edge_label_name(*reply),
                tree->content, tree->length, tree->date, tree->language};
        } catch (const std::exception&) {
          // An invalid timestamp keeps source-query maintenance.
        }
      }
      if (proof) {
        try {
          SourceRuntime::ReplyTreeCount tree{};
          tree.proof = std::move(*proof);
          tree.comment = schema.get_vertex_label_id(tree.proof.comment_label);
          tree.post = schema.get_vertex_label_id(tree.proof.post_label);
          tree.person = schema.get_vertex_label_id(tree.proof.person_label);
          tree.creator = schema.get_edge_label_id(tree.proof.creator_label);
          tree.reply = schema.get_edge_label_id(tree.proof.reply_label);
          const auto source = runtime.nodeLabels[runtime.anchor] == std::set<label_t>{tree.person};
          const auto exactTables = [](const auto& tables, EdgeTableSubscription a,
                                      EdgeTableSubscription b) {
            return tables.size() == 2 &&
                std::find(tables.begin(), tables.end(), a) != tables.end() &&
                std::find(tables.begin(), tables.end(), b) != tables.end();
          };
          bool creatorFound = false, replyFound = false;
          for (size_t i = 0; i < 2; ++i) {
            const auto& tables = runtime.hopTables[i];
            if (exactTables(tables, {tree.creator, tree.comment, tree.person},
                            {tree.creator, tree.post, tree.person}) &&
                pattern_ir_.relsInfo[i].relType == common::QueryRelType::NON_RECURSIVE)
              creatorFound = true;
            else if (exactTables(tables, {tree.reply, tree.comment, tree.comment},
                                 {tree.reply, tree.comment, tree.post}) &&
                pattern_ir_.relsInfo[i].relType != common::QueryRelType::NON_RECURSIVE)
              replyFound = true;
          }
          const auto targetSchema = schema.get_vertex_schema(tree.person);
          size_t visible = 0;
          for (const auto& name : runtime.columns) {
            const auto property = targetSchema->get_property_index(name);
            if (property < 0 || targetSchema->property_types[property].id() != DataTypeId::kInt64)
              throw std::runtime_error("reply tree count target type");
            if (name == row_count_column_) tree.presenceProperty = property;
            else { tree.countProperty = property; ++visible; }
          }
          const auto commentSchema = schema.get_vertex_schema(tree.comment);
          const auto postSchema = schema.get_vertex_schema(tree.post);
          tree.commentContent = commentSchema->get_property_index(
              tree.proof.content_property);
          tree.postContent = postSchema->get_property_index(
              tree.proof.content_property);
          tree.commentLength = commentSchema->get_property_index(
              tree.proof.length_property);
          tree.postLength = postSchema->get_property_index(
              tree.proof.length_property);
          tree.commentDate = commentSchema->get_property_index(
              tree.proof.date_property);
          tree.postDate = postSchema->get_property_index(
              tree.proof.date_property);
          tree.postLanguage = postSchema->get_property_index(
              tree.proof.language_property);
          auto supportedMessage = [&](label_t label, int content, int length, int date) {
            const auto types = schema.get_vertex_properties_id(label);
            return content >= 0 && length >= 0 && date >= 0 &&
                types.at(content) == DataTypeId::kVarchar &&
                (types.at(length) == DataTypeId::kInt32 || types.at(length) == DataTypeId::kInt64) &&
                types.at(date) == DataTypeId::kTimestampMs;
          };
          const bool supported = source && creatorFound && replyFound && visible == 1 &&
              supportedMessage(tree.comment, tree.commentContent, tree.commentLength, tree.commentDate) &&
              supportedMessage(tree.post, tree.postContent, tree.postLength, tree.postDate) &&
              tree.postLanguage >= 0 &&
              schema.get_vertex_properties_id(tree.post).at(tree.postLanguage) == DataTypeId::kVarchar;
          if (FillMaintenanceProfileEnabled())
            LOG(INFO) << "ReplyTreeCountGate source=" << source
                      << " creator=" << creatorFound << " reply=" << replyFound
                      << " visible=" << visible << " supported=" << supported;
          if (supported) runtime.replyTreeCount.emplace(std::move(tree));
        } catch (const std::exception& error) {
          if (FillMaintenanceProfileEnabled())
            LOG(INFO) << "ReplyTreeCountGate error=" << error.what();
          // An unproved physical schema keeps the original source query.
        }
      }
    }
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "ReplyTreeCountProof target=" << target_name_
                << " eligible=" << bool(runtime.replyTreeCount);
    runtime.parentRel.assign(pattern_ir_.nodesInfo.size(), -1);
    if (dependencies.recursiveDistinctCount && runtime.derived && !runtime.node &&
        runtime.pairs.size() == 1 && pattern_ir_.nodesInfo.size() == 4 &&
        pattern_ir_.relsInfo.size() == 3 && dependencies.keys[0] != dependencies.keys[1]) {
      bool valid = true;
      size_t visible = 0;
      const auto [src, dst] = runtime.pairs.front();
      const auto target = schema.get_edge_schema(src, dst, runtime.target);
      for (const auto& name : runtime.columns) {
        const auto property = target->get_property_index(name);
        valid &= property >= 0 && target->properties[property].id() == DataTypeId::kInt64;
        if (name != row_count_column_) {
          ++visible;
          valid &= !name.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX);
        }
      }
      valid &= visible == 1 && runtime.nodeLabels[dependencies.keys[0]] == std::set<label_t>{src} &&
               runtime.nodeLabels[dependencies.keys[1]] == std::set<label_t>{dst};
      size_t current = dependencies.keys[0];
      std::set<size_t> used, visited{current};
      while (valid && current != dependencies.keys[1]) {
        std::vector<size_t> candidates;
        for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
          const auto& rel = pattern_ir_.relsInfo[i];
          if (!used.contains(i) && (rel.srcNodeIdx == current || rel.dstNodeIdx == current))
            candidates.push_back(i);
        }
        if (candidates.size() != 1) { valid = false; break; }
        const auto index = candidates.front();
        const auto& rel = pattern_ir_.relsInfo[index];
        const auto next = rel.srcNodeIdx == current ? rel.dstNodeIdx : rel.srcNodeIdx;
        valid &= rel.edgeType != common::EdgeType::UNDIRECTED && visited.insert(next).second;
        runtime.distinctPath.push_back({index, current, next});
        used.insert(index);
        current = next;
      }
      valid &= runtime.distinctPath.size() == 3;
      if (valid) {
        const auto& proof = *dependencies.recursiveDistinctCount;
        valid &= runtime.distinctPath[1].relation == proof.relationship &&
                 runtime.distinctPath[1].to == proof.node;
        // Distinct relationship tables prevent the outer legs from sharing
        // a physical edge with a recursive witness.
        std::set<label_t> labels;
        for (const auto& step : runtime.distinctPath) {
          std::set<label_t> current_labels;
          for (const auto& table : runtime.hopTables[step.relation]) current_labels.insert(table.edge_label);
          for (auto label : current_labels) valid &= labels.insert(label).second;
        }
        runtime.distinctUpper = proof.upper;
        runtime.forestRootTerminal = true;
        const auto& middle = runtime.distinctPath[1];
        const auto& recursive = pattern_ir_.relsInfo[middle.relation];
        const bool outgoing = (middle.from == recursive.srcNodeIdx) ==
                              (recursive.edgeType == common::EdgeType::OUTGOING);
        for (const auto& table : runtime.hopTables[middle.relation])
          if (runtime.nodeLabels[middle.from].contains(outgoing ? table.dst_label : table.src_label))
            runtime.forestRootTerminal = false;
      }
      if (!valid) runtime.distinctPath.clear();
    }
    if (dependencies.carrierCountRel && !runtime.node && !runtime.derived &&
        runtime.pairs.size() == 1 && dependencies.keys[0] != dependencies.keys[1] &&
        pattern_ir_.relsInfo.size() >= 3 && pattern_ir_.relsInfo.size() <= 4 &&
        pattern_ir_.nodesInfo.size() == pattern_ir_.relsInfo.size()) {
      const auto carrier = *dependencies.carrierCountRel;
      const auto& edge = pattern_ir_.relsInfo[carrier];
      const auto [src, dst] = runtime.pairs.front();
      bool valid = edge.edgeType == common::EdgeType::OUTGOING &&
          edge.srcNodeIdx == dependencies.keys[0] && edge.dstNodeIdx == dependencies.keys[1] &&
          runtime.nodeLabels[edge.srcNodeIdx] == std::set<label_t>{src} &&
          runtime.nodeLabels[edge.dstNodeIdx] == std::set<label_t>{dst};
      size_t visible = 0;
      std::vector<std::string> visible_columns;
      for (const auto& column : runtime.columns) {
        const auto target = schema.get_edge_schema(src, dst, runtime.target);
        const auto property = target->get_property_index(column);
        const auto type = column == row_count_column_ || dependencies.carrierWeights.empty()
                              ? DataTypeId::kInt64 : DataTypeId::kDouble;
        valid &= property >= 0 && target->properties[property].id() == type;
        if (column != row_count_column_) {
          valid &= !column.starts_with(common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX);
          ++visible;
          visible_columns.push_back(column);
        }
      }
      valid &= visible == (dependencies.carrierSecondaryWeights.empty() ? 1 : 2);
      if (!dependencies.carrierSecondaryWeights.empty()) {
        valid &= dependencies.carrierWeights.empty() && visible_columns.size() == 2;
        if (visible_columns.size() == 2)
          runtime.secondaryColumn = visible_columns[1];
      }
      for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
        const auto& rel = pattern_ir_.relsInfo[i];
        valid &= rel.relType == common::QueryRelType::NON_RECURSIVE;
        for (const auto& table : runtime.hopTables[i])
          valid &= (i == carrier) == (table.edge_label == runtime.target);
      }
      std::set<size_t> used{carrier}, visited{dependencies.keys[0]};
      size_t current = dependencies.keys[0];
      while (valid && current != dependencies.keys[1]) {
        std::vector<size_t> candidates;
        for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
          const auto& rel = pattern_ir_.relsInfo[i];
          if (!used.contains(i) && (rel.srcNodeIdx == current || rel.dstNodeIdx == current))
            candidates.push_back(i);
        }
        if (candidates.size() != 1) { valid = false; break; }
        const auto index = candidates.front();
        const auto& rel = pattern_ir_.relsInfo[index];
        const auto next = rel.srcNodeIdx == current ? rel.dstNodeIdx : rel.srcNodeIdx;
        runtime.countPath.push_back({index, current, next});
        used.insert(index);
        valid &= visited.insert(next).second;
        current = next;
      }
      valid &= used.size() == pattern_ir_.relsInfo.size();
      if (valid) {
        runtime.countCarrier = carrier;
        runtime.carrierCountNode = dependencies.carrierCountNode;
        runtime.countDestination = dependencies.keys[1];
        runtime.carrierAfterAggregate = dependencies.carrierAfterAggregate;
        runtime.weightUnit = dependencies.carrierWeightUnit;
        if (!dependencies.carrierSecondaryWeights.empty()) {
          for (const auto& weight : dependencies.carrierSecondaryWeights) {
            uint32_t key = 0;
            for (size_t i = 0; i < weight.labels.size(); ++i)
              key |= uint32_t(resolveVertexLabel(weight.labels[i], catalog, txn, schema)) << (8 * i);
            runtime.secondaryLabelWeights.emplace(key, weight.units);
          }
        }
        runtime.independentPathCache = runtime.carrierAfterAggregate && runtime.countPath.size() == 2;
        std::set<label_t> path_tables;
        for (const auto& step : runtime.countPath) {
          runtime.independentPathCache &= pattern_ir_.relsInfo[step.relation].edgeType != common::EdgeType::UNDIRECTED;
          std::set<label_t> current;
          for (const auto& table : runtime.hopTables[step.relation]) current.insert(table.edge_label);
          for (auto label : current) runtime.independentPathCache &= path_tables.insert(label).second;
        }
        for (const auto& weight : dependencies.carrierWeights) {
          uint32_t key = 0;
          for (size_t i = 0; i < weight.labels.size(); ++i)
            key |= uint32_t(resolveVertexLabel(weight.labels[i], catalog, txn, schema)) << (8 * i);
          runtime.labelWeights.emplace(key, weight.units);
        }
      } else runtime.countPath.clear();
    }
    std::vector<size_t> queue{runtime.anchor};
    std::set<size_t> seen{runtime.anchor};
    auto connect = [&](size_t relCount) {
      for (size_t at = 0; at < queue.size(); ++at)
        for (size_t i = 0; i < relCount; ++i) {
          const auto& rel = pattern_ir_.relsInfo[i];
          auto node = queue[at];
          if (rel.srcNodeIdx != node && rel.dstNodeIdx != node)
            continue;
          auto other = rel.srcNodeIdx == node ? rel.dstNodeIdx : rel.srcNodeIdx;
          if (seen.insert(other).second) {
            runtime.parentRel[other] = i;
            queue.push_back(other);
          }
        }
    };
    // Preserve positive dependency paths. A missing negated edge must never
    // become the path used to locate a positive witness's carrier.
    connect(dependencies.positiveRels);
    connect(pattern_ir_.relsInfo.size());
    if (queue.size() != runtime.nodeLabels.size())
      THROW_RUNTIME_ERROR(
          "FILL source pattern has a disconnected carrier dependency; "
          "incremental maintenance requires a connected pattern");
    runtime.directCarrierEdges = runtime.node && dependencies.singleQueryPart &&
        dependencies.positiveRels == pattern_ir_.relsInfo.size() &&
        pattern_ir_.nodesInfo.size() == 2 && pattern_ir_.relsInfo.size() == 2 &&
        std::all_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(), [&](const auto& rel) {
          return rel.relType == common::QueryRelType::NON_RECURSIVE &&
                 rel.edgeType != common::EdgeType::UNDIRECTED && rel.srcNodeIdx != rel.dstNodeIdx &&
                 (rel.srcNodeIdx == runtime.anchor || rel.dstNodeIdx == runtime.anchor);
        });
    // The event's nearer endpoint locates every affected carrier without
    // traversing the changed edge only for a connected positive tree.
    // A derived relation is refreshed per first projected endpoint (the
    // anchor), so any positive tree rooted there qualifies, whatever its size
    // (e.g. BI11 same-country KNOWS: KNOWS plus two located-in chains). Bind
    // changes to the actual relationship occurrence; treating both endpoints
    // as every same-label node expands unrelated source keys (one ISPARTOF
    // change reached every person of the country through all four PLACE
    // positions, per event).
    const bool recursiveTree = runtime.node && dependencies.partitionedNodeAggregate &&
                               !dependencies.singleQueryPart &&
        std::all_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(), [&](const auto& rel) {
          if (rel.relType == common::QueryRelType::NON_RECURSIVE) return true;
          const auto& labels = runtime.nodeLabels[rel.srcNodeIdx];
          if (labels.size() != 1 || labels != runtime.nodeLabels[rel.dstNodeIdx]) return false;
          const auto ri = pattern_ir_.relUniqueNameToPos.at(rel.uniqName);
          return std::all_of(runtime.hopTables[ri].begin(), runtime.hopTables[ri].end(),
              [&](const auto& table) { return labels.contains(table.src_label) && labels.contains(table.dst_label); });
        });
    if ((runtime.node || runtime.derived) &&
        (dependencies.singleQueryPart || recursiveTree) &&
        dependencies.positiveRels == pattern_ir_.relsInfo.size() &&
        queue.size() == runtime.nodeLabels.size() &&
        pattern_ir_.relsInfo.size() + 1 == runtime.nodeLabels.size() &&
        (recursiveTree || std::all_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
                    [](const auto& rel) {
                      return rel.relType == common::QueryRelType::NON_RECURSIVE;
                    }))) {
      runtime.recursiveCarrierTree = recursiveTree;
      runtime.edgeCarrierOrder = queue;
      runtime.edgeCarrierDepth.resize(queue.size());
      for (auto node : queue) {
        if (node == runtime.anchor)
          continue;
        const auto& rel = pattern_ir_.relsInfo[runtime.parentRel[node]];
        const auto parent = rel.srcNodeIdx == node ? rel.dstNodeIdx
                                                   : rel.srcNodeIdx;
        runtime.edgeCarrierDepth[node] = runtime.edgeCarrierDepth[parent] + 1;
      }
    }
    std::unique_ptr<execution::ExprBase> recursiveEdgePredicate;
    auto compile = [&](bool proof, const std::vector<std::string>& labels,
                       bool keyed =
                           false) -> std::unique_ptr<execution::Pipeline> {
      auto* gopt = dynamic_cast<GOptPlanner*>(planner);
      auto plan = keyed && gopt ? gopt->compileKeyedMaterializedSource(
                                      aux.getSourceQuery(), proof, labels)
                                : planner->compileMaterializedSource(
                                      aux.getSourceQuery(), proof, labels);
      if (!plan) {
        if (proof)
          return nullptr;
        THROW_RUNTIME_ERROR("Cannot compile FILL source: " +
                            plan.error().ToString());
      }
      auto parsed =
          execution::PlanParser::get().parse_execute_pipeline_with_meta(
              schema, execution::ContextMeta(), *plan);
      if (!parsed) {
        if (proof)
          return nullptr;
        LOG(ERROR) << "FILL source physical plan: " << plan->DebugString();
        THROW_RUNTIME_ERROR("Cannot execute FILL source: " +
                            parsed.error().ToString());
      }
      // Reuse the executable source's per-hop comparison. Restrict this
      // proof to a single WALK occurrence and one physical edge table so the
      // expression binds the identical edge property in either direction.
      if (!keyed && !proof && dependencies.plainAggregateMatch &&
          dependencies.hasRecursivePredicate && !dependencies.hasRecursiveNodePredicate &&
          runtime.node && pattern_ir_.relsInfo.size() == 1 &&
          pattern_ir_.relsInfo.front().relType == common::QueryRelType::VARIABLE_LENGTH_WALK &&
          runtime.hopTables.front().size() == 1) {
        for (const auto& operation : plan->plan()) {
          if (!operation.opr().has_path()) continue;
          const auto& params = operation.opr().path().base().edge_expand().params();
          const auto& predicate = params.predicate();
          if (predicate.operators_size() == 3 && predicate.operators(0).has_var() &&
              predicate.operators(0).var().property().has_key() &&
              predicate.operators(1).has_logical() && predicate.operators(2).has_const_())
            recursiveEdgePredicate = execution::parse_expression(
                predicate, execution::ContextMeta(), execution::VarType::kEdge);
        }
      }
      // Prove a plain DISTINCT endpoint query from its complete physical plan.
      // Filters, OPTIONAL, global limits/order, extra projections and other
      // query parts cannot enter the forest shortcut.
      if (!proof && !keyed && runtime.derived && runtime.columns.empty() &&
          dependencies.singleQueryPart && dependencies.positiveRels == 1 &&
          dependencies.keys.size() == 2 && dependencies.keys[0] != dependencies.keys[1] &&
          pattern_ir_.nodesInfo.size() == 2 && pattern_ir_.relsInfo.size() == 1 &&
          pattern_ir_.relsInfo[0].edgeType != common::EdgeType::UNDIRECTED &&
          labels.size() == 2 && plan->plan_size() == 6 &&
          plan->plan(0).opr().has_scan() && plan->plan(1).opr().has_path() &&
          plan->plan(2).opr().has_vertex() && plan->plan(3).opr().has_project() &&
          plan->plan(4).opr().has_dedup() && plan->plan(5).opr().has_sink()) {
        const auto src = schema.get_vertex_label_id(labels[0]);
        const auto dst = schema.get_vertex_label_id(labels[1]);
        const auto& scan = plan->plan(0).opr().scan();
        const auto& path = plan->plan(1).opr().path();
        const auto& vertex = plan->plan(2).opr().vertex();
        const auto& projection = plan->plan(3).opr().project();
        const auto& dedup = plan->plan(4).opr().dedup();
        const auto& sink = plan->plan(5).opr().sink();
        auto plain = [](const auto& params) {
          return !params.has_predicate() && !params.has_limit() &&
                 params.extra().empty() &&
                 (params.sample_ratio() == 0 || params.sample_ratio() == 1);
        };
        bool valid = scan.has_alias() && !scan.has_idx_predicate() &&
            !scan.is_count_only() && plain(scan.params()) &&
            !path.is_optional() && !path.has_condition() && !path.has_extra_info() &&
            path.path_opt() == physical::PathExpand_PathOpt_ARBITRARY &&
            path.hop_range().lower() >= 0 && path.hop_range().upper() > path.hop_range().lower() &&
            !path.base().edge_expand().is_optional() &&
            plain(path.base().edge_expand().params()) && plain(path.base().get_v().params()) &&
            vertex.has_alias() && plain(vertex.params()) &&
            !projection.is_append() && projection.mappings_size() == 2 && dedup.keys_size() == 2 &&
            (sink.tags_size() == 0 || sink.tags_size() == 2);
        std::array<int, 2> inputs{-1, -1}, outputs{-1, -1};
        if (valid) for (int i = 0; i < 2; ++i) {
          const auto& mapping = projection.mappings(i);
          valid &= mapping.has_alias() && mapping.expr().operators_size() == 1;
          if (!valid) break;
          const auto& op = mapping.expr().operators(0);
          valid &= op.has_var() && op.var().has_tag() && op.var().has_property() &&
                   op.var().property().has_key() &&
                   op.var().property().key().name() == schema.get_vertex_primary_key_name(i == 0 ? src : dst);
          inputs[i] = op.var().tag().id(); outputs[i] = mapping.alias().value();
          if (sink.tags_size() == 2)
            valid &= sink.tags(i).has_tag() && sink.tags(i).tag().value() == outputs[i];
        }
        const bool source_on_scan = inputs[0] == scan.alias().value();
        valid &= (source_on_scan && inputs[1] == vertex.alias().value()) ||
                 (inputs[0] == vertex.alias().value() && inputs[1] == scan.alias().value());
        const auto scan_labels = execution::parse_tables(scan.params());
        const auto end_labels = execution::parse_tables(vertex.params());
        valid &= scan_labels == std::vector<label_t>{source_on_scan ? src : dst} &&
                 end_labels == std::vector<label_t>{source_on_scan ? dst : src};
        std::set<int> dedup_tags;
        for (const auto& key : dedup.keys()) {
          valid &= key.has_tag() && !key.has_property();
          dedup_tags.insert(key.tag().id());
        }
        valid &= dedup_tags == std::set<int>{outputs[0], outputs[1]};
        const auto direction = path.base().edge_expand().direction();
        valid &= direction != physical::EdgeExpand_Direction_BOTH &&
                 (!path.has_start_tag() || path.start_tag().value() == scan.alias().value()) &&
                 (!vertex.has_tag() || vertex.tag().value() == (path.has_alias() ? path.alias().value() : -1)) &&
                 vertex.opt() == (direction == physical::EdgeExpand_Direction_IN
                                     ? physical::GetV_VOpt_START : physical::GetV_VOpt_END);
        const bool outgoing = source_on_scan == (direction == physical::EdgeExpand_Direction_OUT);
        std::set<std::tuple<label_t,label_t,label_t>> actual, declared;
        if (plan->plan(1).meta_data_size())
          for (const auto& hop : execution::parse_label_triplets(plan->plan(1).meta_data(0)))
            actual.emplace(hop.src_label, hop.dst_label, hop.edge_label);
        for (const auto& hop : runtime.hopTables[0]) {
          declared.emplace(hop.src_label, hop.dst_label, hop.edge_label);
          valid &= (outgoing ? hop.src_label : hop.dst_label) != dst;
        }
        valid &= !actual.empty() && actual == declared;
        if (valid)
          runtime.forestPlans[{src,dst}] = {outgoing,
              static_cast<uint32_t>(path.hop_range().lower()),
              static_cast<uint32_t>(path.hop_range().upper()), runtime.hopTables[0],
              aux.getRecursiveRelUpperBound() == UINT32_MAX &&
                  path.hop_range().upper() >= INT32_MAX};
      }
      if (keyed && runtime.node && dependencies.partitionedNodeAggregate)
        runtime.partitionedNodePlan = *plan;
      if (keyed && runtime.derived && dependencies.partitionedPairAggregate)
        runtime.partitionedPairPlans[{schema.get_vertex_label_id(labels[0]),
                                      schema.get_vertex_label_id(labels[1])}] = *plan;
      return std::make_unique<execution::Pipeline>(std::move(parsed->first));
    };
    if (runtime.node) {
      runtime.pipeline = compile(false, {aux.getTableName()});
      runtime.keyedPipeline = compile(false, {aux.getTableName()}, true);
    } else
      for (const auto& pair : runtime.pairs) {
        const std::vector<std::string> labels{
            schema.get_vertex_label_name(pair.first),
            schema.get_vertex_label_name(pair.second)};
        runtime.pairPipelines[pair] = compile(false, labels);
        runtime.keyedPairPipelines[pair] = compile(false, labels, true);
        if (runtime.derived && runtime.columns.empty()) {
          runtime.pairProofs[pair] = compile(true, labels);
          runtime.keyedPairProofs[pair] = compile(true, labels, true);
        }
      }
    // A source-backed MIN/MAX can still use the generic catalog matcher for
    // the insertion candidate. Keep the keyed source pipeline for the rare
    // deletion that removes the stored extreme. This gate excludes query
    // shapes whose complete source rows are not the pattern's derivations.
    const bool recursiveWalkExtremum = std::any_of(
        pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
        [](const auto& rel) {
          return rel.relType != common::QueryRelType::NON_RECURSIVE;
        });
    // The local matcher is constructed from the catalog pattern. Bind each
    // interval to the same occurrence in the reparsed positive source.
    bool recursiveBoundsMatch = true;
    std::set<size_t> uniquePathOccurrences;
    const auto& catalogRels = aux.getPatternIR().relsInfo;
    // With a positive minimum length, removing cycles can make a path
    // too short. On a directed acyclic graph of label transitions, every
    // physical walk is already vertex-simple for every database instance.
    auto acyclicLabelTransitions = [&](size_t idx) {
      if (pattern_ir_.relsInfo[idx].edgeType == common::EdgeType::UNDIRECTED)
        return false;
      std::map<label_t, std::set<label_t>> next;
      std::map<label_t, size_t> indegree;
      for (const auto& table : runtime.hopTables[idx]) {
        indegree.try_emplace(table.src_label, 0);
        if (next[table.src_label].insert(table.dst_label).second)
          ++indegree[table.dst_label];
      }
      std::vector<label_t> roots;
      for (const auto& [label, degree] : indegree)
        if (!degree) roots.push_back(label);
      for (size_t i = 0; i < roots.size(); ++i)
        for (auto dest : next[roots[i]])
          if (--indegree[dest] == 0) roots.push_back(dest);
      return roots.size() == indegree.size();
    };
    for (const auto& [idx, bounds] : dependencies.recursiveBounds) {
      if (idx >= catalogRels.size()) { recursiveBoundsMatch = false; break; }
      const auto& rel = pattern_ir_.relsInfo[idx];
      const auto& stored = catalogRels[idx];
      // With lower bound zero, erasing cycles gives a simple path no
      // longer than the original walk. Endpoint MIN/MAX therefore sees the
      // same values under WALK, TRAIL and ACYCLIC for every upper bound.
      const bool unique = rel.relType == common::QueryRelType::VARIABLE_LENGTH_TRAIL ||
                          rel.relType == common::QueryRelType::VARIABLE_LENGTH_ACYCLIC;
      // A nonempty directed walk between distinct vertices can be shortened
      // to a trail. For equal endpoints keep a cycle through the start.
      const bool walkEquivalent = unique && (bounds.first == 0 || acyclicLabelTransitions(idx) ||
          (bounds.first == 1 && rel.relType == common::QueryRelType::VARIABLE_LENGTH_TRAIL &&
           rel.edgeType != common::EdgeType::UNDIRECTED));
      if (unique && !walkEquivalent && bounds.second < INT32_MAX)
        uniquePathOccurrences.insert(idx);
      recursiveBoundsMatch &= bounds.first < INT32_MAX &&
          (bounds.second < INT32_MAX || bounds.second == UINT32_MAX) &&
          rel.srcNodeIdx == stored.srcNodeIdx &&
          rel.dstNodeIdx == stored.dstNodeIdx && rel.relLabels == stored.relLabels &&
          rel.edgeType == stored.edgeType && rel.relType == stored.relType &&
          (rel.relType == common::QueryRelType::VARIABLE_LENGTH_WALK ||
           walkEquivalent || uniquePathOccurrences.contains(idx));
    }
    if (((runtime.node && !runtime.directNodeExtremum) ||
         (!runtime.node && !runtime.derived && runtime.pairs.size() == 1)) &&
        dependencies.plainAggregateMatch && (!dependencies.hasRecursivePredicate || recursiveEdgePredicate) &&
        dependencies.positiveRels == pattern_ir_.relsInfo.size() &&
        aux.getExistsPredicates().empty() &&
        (!dependencies.hasMatchPredicate || aux.getPredicateExpr()) &&
        !row_count_column_.empty() && runtime.columns.size() >= 2 &&
        !pattern_ir_.relsInfo.empty() &&
        recursiveBoundsMatch) {
      try {
        auto matchAux = aux;
        matchAux.setAggregateNumericContract(
            catalog::FillAggregateNumericContract::SIGNED_INTEGER_CHECKED);
        auto matcher = std::make_unique<PatternMaterializedIndex>(
            matchAux, schema, catalog, txn, max_maintenance_workers_,
            nullptr, nullptr);
        if (matcher->ast_runtime_) {
          matcher->ast_runtime_->recursive_edge_predicate = std::move(recursiveEdgePredicate);
          matcher->ast_runtime_->unique_path_occurrences = std::move(uniquePathOccurrences);
        }
        for (const auto& [idx, bounds] : dependencies.recursiveBounds)
          if (bounds.first != 0 || bounds.second != UINT32_MAX)
            matcher->bounded_extremum_walks_.emplace(idx, bounds);
        const auto visible = runtime.columns[0] == row_count_column_
            ? runtime.columns[1] : runtime.columns[0];
        const auto [sourceLabel, destinationLabel] = runtime.node
            ? std::pair<label_t, label_t>{0, 0} : runtime.pairs.front();
        const auto targetProperty = runtime.node
            ? schema.get_vertex_schema(runtime.target)->get_property_index(visible)
            : schema.get_edge_schema(sourceLabel, destinationLabel, runtime.target)
                  ->get_property_index(visible);
        const auto presenceProperty = runtime.node
            ? schema.get_vertex_schema(runtime.target)->get_property_index(row_count_column_)
            : schema.get_edge_schema(sourceLabel, destinationLabel, runtime.target)
                  ->get_property_index(row_count_column_);
        const auto types = runtime.node
            ? schema.get_vertex_properties_id(runtime.target)
            : schema.get_edge_properties_id(sourceLabel, destinationLabel, runtime.target);
        for (size_t ci = 0; ci < matcher->aggregate_columns_.size(); ++ci) {
          const auto& column = matcher->aggregate_columns_[ci];
          if ((column.funcType != AggregateFuncType::kMin &&
               column.funcType != AggregateFuncType::kMax) ||
              column.astExpr == nullptr ||
              column.targetPropId != targetProperty ||
              (recursiveWalkExtremum &&
               std::any_of(column.astTags.begin(), column.astTags.end(),
                           [&](const auto tag) {
                 return tag >= pattern_ir_.nodesInfo.size();
               })) ||
              matcher->aggregate_columns_.size() != runtime.columns.size() ||
              std::count_if(matcher->aggregate_columns_.begin(),
                            matcher->aggregate_columns_.end(),
                            [&](const auto& other) {
                              return other.funcType == AggregateFuncType::kCount &&
                                     other.targetPropName == row_count_column_;
                            }) != 1 ||
              targetProperty < 0 || presenceProperty < 0 ||
              types.at(presenceProperty) != DataTypeId::kInt64 ||
              matcher->traversal_plans_.empty())
            continue;
          const auto valueType = types.at(targetProperty);
          if (valueType != DataTypeId::kInt32 &&
              valueType != DataTypeId::kInt64 &&
              valueType != DataTypeId::kUInt32 &&
              valueType != DataTypeId::kUInt64 &&
              valueType != DataTypeId::kFloat &&
              valueType != DataTypeId::kDouble &&
              valueType != DataTypeId::kVarchar &&
              valueType != DataTypeId::kDate &&
              valueType != DataTypeId::kTimestampMs &&
              valueType != DataTypeId::kInterval &&
              valueType != DataTypeId::kBoolean)
            continue;
          const bool minimum = column.funcType == AggregateFuncType::kMin;
          std::vector<SourceRuntime::GeneralExtremumColumn> extraColumns;
          bool complete = true;
          for (size_t otherCi = 0; otherCi < matcher->aggregate_columns_.size(); ++otherCi) {
            if (otherCi == ci) continue;
            const auto& other = matcher->aggregate_columns_[otherCi];
            if (other.funcType == AggregateFuncType::kCount &&
                other.targetPropName == row_count_column_) continue;
            const auto property = runtime.node
                ? schema.get_vertex_schema(runtime.target)->get_property_index(other.targetPropName)
                : schema.get_edge_schema(sourceLabel, destinationLabel, runtime.target)
                      ->get_property_index(other.targetPropName);
            if ((other.funcType != AggregateFuncType::kMin &&
                 other.funcType != AggregateFuncType::kMax) ||
                other.astExpr == nullptr || property < 0 ||
                (recursiveWalkExtremum &&
                 std::any_of(other.astTags.begin(), other.astTags.end(),
                             [&](const auto tag) {
                   return tag >= pattern_ir_.nodesInfo.size();
                 }))) {
              complete = false;
              break;
            }
            const auto type = types.at(property);
            if (type != DataTypeId::kInt32 && type != DataTypeId::kInt64 &&
                type != DataTypeId::kUInt32 && type != DataTypeId::kUInt64 &&
                type != DataTypeId::kFloat && type != DataTypeId::kDouble &&
                type != DataTypeId::kVarchar && type != DataTypeId::kDate &&
                type != DataTypeId::kTimestampMs && type != DataTypeId::kInterval &&
                type != DataTypeId::kBoolean) {
              complete = false;
              break;
            }
            extraColumns.push_back({otherCi, other.funcType == AggregateFuncType::kMin,
                                    type, property});
          }
          if (!complete) continue;
          if (runtime.node)
            runtime.generalNodeExtremum.emplace(
                SourceRuntime::GeneralNodeExtremum{
                    std::move(matcher), ci, minimum, valueType,
                    targetProperty, presenceProperty, {}});
          else
            runtime.generalRelExtremum.emplace(
                SourceRuntime::GeneralRelExtremum{
                    std::move(matcher), ci, minimum, sourceLabel,
                    destinationLabel, valueType, targetProperty,
                    presenceProperty, {}});
          if (runtime.node)
            runtime.generalNodeExtremum->extraColumns = std::move(extraColumns);
          else
            runtime.generalRelExtremum->extraColumns = std::move(extraColumns);
          break;
        }
      } catch (const std::exception& error) {
        VLOG(1) << "Generic MIN/MAX matcher unavailable for " << target_name_
                << ": " << error.what();
      }
    }
    runtime.initializationIdentity = sourceInitializationIdentity(
        aux, pattern_ir_, schema, catalog, txn, runtime.node, runtime.target);
    return;
  }
  const auto& targetColumns = aux.getTargetColumns();

  auto initializeTargetName = [&](bool include_columns) {
    target_name_ = aux.getTableName() + "(";
    if (include_columns) {
      bool first = true;
      for (const auto& targetColumn : targetColumns) {
        if (targetColumn.starts_with(
                common::InternalKeyword::FILL_AGGREGATE_STATE_PREFIX)) {
          continue;
        }
        if (!first)
          target_name_ += ',';
        target_name_ += targetColumn;
        first = false;
      }
    }
    target_name_ += ')';
    std::transform(target_name_.begin(), target_name_.end(),
                   target_name_.begin(),
                   [](unsigned char c) { return std::toupper(c); });
  };

  bool hasAggregate = false;
  bool hasNodeProperty = false;
  for (const auto& col : aux.getIndexColumnInfos()) {
    hasAggregate |=
        col->columnType == IndexColumnType::NODE_AGGREGATE ||
        col->columnType == IndexColumnType::REL_AGGREGATE ||
        col->columnType == IndexColumnType::REL_COMPUATION_WITH_AGGREGATION;
    hasNodeProperty |= col->columnType == IndexColumnType::NODE_PROPERTY;
  }
  predicate_expr_ = aux.getPredicateExpr();
  if (predicate_expr_ && FillMaintenanceProfileEnabled())
    LOG(INFO) << "FillMaintenancePredicate " << aux.getTableName() << " "
              << predicate_expr_->ShortDebugString();
  const bool derivedDistinctCount = aux.getIndexColumnInfos().size() == 1 &&
      aux.getIndexColumnInfos()[0]->columnType == IndexColumnType::REL_AGGREGATE &&
      static_cast<const catalog::RelIndexColnumInfo&>(*aux.getIndexColumnInfos()[0]).aggregateFuncName == "COUNT_DISTINCT";
  if (aux.usesWorkloadCompatibility() && hasAggregate &&
      aux.getFillType() == FillEntryType::REL && aux.getRowCountColumn().empty() && !derivedDistinctCount &&
      std::none_of(aux.getPatternIR().relsInfo.begin(), aux.getPatternIR().relsInfo.end(),
                   [&](const auto& rel) { return rel.uniqName == aux.getTableUniqName(); })) {
    THROW_RUNTIME_ERROR(
        "Derived aggregate workload FILL requires explicit rebuilding; "
        "incremental maintenance needs independent row-count state.");
  }
  const bool hasPredicate = predicate_expr_ != nullptr ||
                            !aux.getExistsPredicates().empty();
  const bool isPropertyFreeDerivedRel =
      fill_type_ == static_cast<uint8_t>(FillEntryType::REL) &&
      targetColumns.empty();
  if (hasPredicate && !hasAggregate && !isPropertyFreeDerivedRel) {
    THROW_RUNTIME_ERROR(
        "PatternMaterializedIndex: MATCH-WHERE currently requires the general "
        "aggregate strategy");
  }
  if (hasPredicate && hasNodeProperty) {
    THROW_RUNTIME_ERROR(
        "PatternMaterializedIndex: MATCH-WHERE with point-property pushdown "
        "columns is not supported");
  }

  auto attachStrategy =
      [&](std::unique_ptr<detail::MaintenanceStrategy> strategy) {
        for (label_t label : strategy->watched_edge_labels()) {
          watched_edge_labels_.insert(label);
        }
        for (const auto& table : strategy->watched_edge_tables()) {
          if (std::find(watched_edge_tables_.begin(),
                        watched_edge_tables_.end(),
                        table) == watched_edge_tables_.end()) {
            watched_edge_tables_.push_back(table);
          }
        }
        strategy_delegates_.push_back(std::move(strategy));
      };

  // Strategy selection is inferred from PatternIR/columns. The registry sees
  // only this unified maintainer, even when a specialized implementation is
  // used internally.
  if (aux.isVariadicRelIndex()) {
    if (aux.getRecursiveRelLowerBound() == 0) {
      const auto& pattern = aux.getPatternIR();
      const auto& relation = pattern.relsInfo.at(0);
      const auto sourceLabels = resolveAllNodeLabels(
          pattern.nodesInfo.at(relation.srcNodeIdx), catalog, txn, schema);
      const auto targetLabels = resolveAllNodeLabels(
          pattern.nodesInfo.at(relation.dstNodeIdx), catalog, txn, schema);
      for (const auto label : sourceLabels) {
        if (std::find(targetLabels.begin(), targetLabels.end(), label) != targetLabels.end() &&
            schema.has_edge_label(label, label, *produced_edge_label_))
          zero_hop_vertex_labels_.push_back(label);
      }
    }
    initializeTargetName(/*include_columns=*/false);
    attachStrategy(std::make_unique<detail::VariadicRelStrategy>(aux, schema,
                                                                 catalog, txn,
                                                                 fill_registry));
    return;
  }

  if (hasNodeProperty) {
    try {
      auto pushdown = std::make_unique<detail::VertexPushdownStrategy>(
          aux, schema, catalog, txn);
      if (pushdown->target_column_count() > 0) {
        attachStrategy(std::move(pushdown));
      }
    } catch (const std::exception& e) {
      if (!hasAggregate) {
        throw;
      }
      LOG(WARNING) << "PatternMaterializedIndex: point-pushdown "
                      "strategy unavailable for mixed index: "
                   << e.what();
    }
  }

  if (!hasAggregate && !isPropertyFreeDerivedRel) {
    if (strategy_delegates_.empty()) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: no compatible maintenance "
          "strategy for index " +
          aux.getTableName());
    }
    initializeTargetName(
        /*include_columns=*/fill_type_ ==
        static_cast<uint8_t>(FillEntryType::NODE));
    return;
  }
  general_pattern_strategy_enabled_ = true;

  // The index now stores a pre-merged full PatternIR — no manual merging
  // needed.
  pattern_ir_ = aux.getPatternIR();

  // Rebuild name→position maps (the stored IR may have been deserialized).
  pattern_ir_.nodeUniqNameToPos.clear();
  pattern_ir_.relUniqueNameToPos.clear();
  for (size_t i = 0; i < pattern_ir_.nodesInfo.size(); ++i) {
    pattern_ir_.nodeUniqNameToPos[pattern_ir_.nodesInfo[i].uniqName] = i;
  }
  for (size_t i = 0; i < pattern_ir_.relsInfo.size(); ++i) {
    pattern_ir_.relUniqueNameToPos[pattern_ir_.relsInfo[i].uniqName] = i;
  }

  const auto& nodesInfo = pattern_ir_.nodesInfo;
  const auto& relsInfo = pattern_ir_.relsInfo;
  const size_t numNodes = nodesInfo.size();
  const size_t numEdges = relsInfo.size();

  // --- Resolve node labels ---
  node_labels_.resize(numNodes);
  node_all_labels_.resize(numNodes);
  for (size_t i = 0; i < numNodes; ++i) {
    NEUG_ASSERT(!nodesInfo[i].nodeLabels.empty());
    node_labels_[i] =
        resolveVertexLabel(nodesInfo[i].nodeLabels[0], catalog, txn, schema);
    node_all_labels_[i] =
        resolveAllNodeLabels(nodesInfo[i], catalog, txn, schema);
  }

  // --- Build per-edge label combinations (multi-label support) ---
  path_edges_.resize(numEdges);
  for (size_t ei = 0; ei < numEdges; ++ei) {
    const auto& rel = relsInfo[ei];
    NEUG_ASSERT(!rel.relLabels.empty());
    PathEdgeInfo& hop = path_edges_[ei];

    auto srcLabels =
        resolveAllNodeLabels(nodesInfo[rel.srcNodeIdx], catalog, txn, schema);
    auto dstLabels =
        resolveAllNodeLabels(nodesInfo[rel.dstNodeIdx], catalog, txn, schema);

    for (auto sl : srcLabels) {
      for (auto dl : dstLabels) {
        hop.label_pairs.emplace_back(sl, dl);
      }
    }

    for (const auto relLabel : rel.relLabels) {
      const auto edgeLabel = resolveEdgeLabel(relLabel, catalog, txn, schema);
      // Catalog tables for different endpoint-label pairs can resolve to the
      // same storage edge label. An occurrence needs one traversal plan per
      // storage label: duplicate plans would apply an aggregated delta twice.
      // Keep every endpoint pair below, and deduplicate only within this hop
      // so separate occurrences of the same relation still get their plans.
      if (std::find(hop.edge_labels.begin(), hop.edge_labels.end(), edgeLabel) ==
          hop.edge_labels.end()) {
        hop.edge_labels.push_back(edgeLabel);
      }
    }
    hop.edge_label = hop.edge_labels.front();
    hop.is_outgoing = (rel.edgeType == common::EdgeType::OUTGOING);
    for (const auto edgeLabel : hop.edge_labels) {
      watched_edge_labels_.insert(edgeLabel);
    }

    auto addPhysicalTable = [&](label_t actual_src, label_t actual_dst,
                                label_t edge_label) {
      if (!schema.has_edge_label(actual_src, actual_dst, edge_label)) {
        return;
      }
      const std::pair<label_t, label_t> label_pair{actual_src, actual_dst};
      if (std::find(hop.physical_label_pairs.begin(),
                    hop.physical_label_pairs.end(),
                    label_pair) == hop.physical_label_pairs.end()) {
        hop.physical_label_pairs.push_back(label_pair);
      }
      const EdgeTableSubscription subscription{edge_label, actual_src,
                                               actual_dst};
      if (std::find(watched_edge_tables_.begin(), watched_edge_tables_.end(),
                    subscription) == watched_edge_tables_.end()) {
        watched_edge_tables_.push_back(subscription);
      }
    };
    if (rel.relType != common::QueryRelType::NON_RECURSIVE) {
      for (const auto& [key, edge_schema] : schema.get_all_edge_schemas()) {
        (void) edge_schema;
        auto [actual_src, actual_dst, actual_edge] =
            schema.parse_edge_label(key);
        if (std::find(hop.edge_labels.begin(), hop.edge_labels.end(),
                      actual_edge) != hop.edge_labels.end()) {
          addPhysicalTable(actual_src, actual_dst, actual_edge);
        }
      }
    } else {
      for (const auto edgeLabel : hop.edge_labels) {
        for (const auto& [sl, dl] : hop.label_pairs) {
          if (rel.edgeType == common::EdgeType::OUTGOING) {
            addPhysicalTable(sl, dl, edgeLabel);
          } else if (rel.edgeType == common::EdgeType::INCOMING) {
            addPhysicalTable(dl, sl, edgeLabel);
          } else {
            addPhysicalTable(sl, dl, edgeLabel);
            addPhysicalTable(dl, sl, edgeLabel);
          }
        }
      }
    }
  }

  // Subquery-only relationships must be subscribed independently of the
  // outer PatternIR: inserting the first witness retracts an anti-join row,
  // while deleting its last witness restores that row.
  for (const auto& stored : aux.getExistsPredicates()) {
    if (stored.srcNodePos >= numNodes || stored.dstNodePos >= numNodes) {
      THROW_RUNTIME_ERROR("FILL existential predicate has an invalid outer binding");
    }
    ExistsPredicate predicate{static_cast<uint32_t>(stored.srcNodePos),
                              static_cast<uint32_t>(stored.dstNodePos),
                              stored.negated, stored.directed, {}, {}, {}};
    for (auto table : stored.srcTableIDs)
      predicate.srcLabels.push_back(resolveVertexLabel(table, catalog, txn, schema));
    for (auto table : stored.dstTableIDs)
      predicate.dstLabels.push_back(resolveVertexLabel(table, catalog, txn, schema));
    auto addTable = [&](label_t src, label_t dst, label_t edge) {
      if (!schema.has_edge_label(src, dst, edge))
        return;
      const EdgeTableSubscription table{edge, src, dst};
      if (std::find(predicate.tables.begin(), predicate.tables.end(), table) ==
          predicate.tables.end())
        predicate.tables.push_back(table);
      watched_edge_labels_.insert(edge);
      if (std::find(watched_edge_tables_.begin(), watched_edge_tables_.end(), table) ==
          watched_edge_tables_.end())
        watched_edge_tables_.push_back(table);
    };
    for (auto table : stored.relTableIDs) {
      const auto edge = resolveEdgeLabel(table, catalog, txn, schema);
      for (auto src : predicate.srcLabels) {
        for (auto dst : predicate.dstLabels) {
          addTable(src, dst, edge);
          if (!predicate.directed)
            addTable(dst, src, edge);
        }
      }
    }
    exists_predicates_.push_back(std::move(predicate));
  }

  // --- Resolve anchor position ---
  const auto& indexColumnInfos = aux.getIndexColumnInfos();

  if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
    auto ancIt = pattern_ir_.nodeUniqNameToPos.find(aux.getTableUniqName());
    NEUG_ASSERT(ancIt != pattern_ir_.nodeUniqNameToPos.end());
    anchor_pos_ = static_cast<uint32_t>(ancIt->second);
    NEUG_ASSERT(anchor_pos_ < numNodes);
    anchor_label_ = node_labels_[anchor_pos_];
  } else {
    const auto& tableName = aux.getTableName();
    anchor_edge_label_ = schema.get_edge_label_id(tableName);
    if (aux.getSrcTableId() == UINT32_MAX ||
        aux.getDstTableId() == UINT32_MAX) {
      THROW_RUNTIME_ERROR("PatternMaterializedIndex: REL FILL '" + tableName +
                          "' is missing materialized edge endpoint metadata");
    }
    anchor_src_label_ =
        resolveVertexLabel(aux.getSrcTableId(), catalog, txn, schema);
    anchor_dst_label_ =
        resolveVertexLabel(aux.getDstTableId(), catalog, txn, schema);
    if (!schema.has_edge_label(anchor_src_label_, anchor_dst_label_,
                               anchor_edge_label_)) {
      THROW_RUNTIME_ERROR(
          "PatternMaterializedIndex: materialized edge table '" + tableName +
          "' has no resolved physical sub-table");
    }
    anchor_label_pairs_.emplace_back(anchor_src_label_, anchor_dst_label_);

    // Existing-edge FILLs (e.g. a property on KNOWS) have an anchor relation
    // in PatternIR. Derived-edge FILLs (e.g. BI4_MESSAGE_COUNT) do not.
    for (size_t ei = 0; ei < numEdges; ++ei) {
      const auto& rel = relsInfo[ei];
      if (rel.relLabels.empty())
        continue;
      auto* entry = catalog.getTableCatalogEntry(txn, rel.relLabels[0]);
      if (entry != nullptr && entry->getLabel(&catalog, txn) == tableName) {
        anchor_edge_pos_ = static_cast<uint32_t>(ei);
        break;
      }
    }
    if (anchor_edge_pos_ != UINT32_MAX) {
      anchor_src_pos_ =
          static_cast<uint32_t>(relsInfo[anchor_edge_pos_].srcNodeIdx);
      anchor_dst_pos_ =
          static_cast<uint32_t>(relsInfo[anchor_edge_pos_].dstNodeIdx);
    } else {
      auto findEndpointByUniqName = [&](const std::string& uniqName) {
        if (uniqName.empty())
          return UINT32_MAX;
        auto it = pattern_ir_.nodeUniqNameToPos.find(uniqName);
        return it == pattern_ir_.nodeUniqNameToPos.end()
                   ? UINT32_MAX
                   : static_cast<uint32_t>(it->second);
      };
      auto findUniqueEndpoint = [&](uint32_t table_id,
                                    const char* endpoint) -> uint32_t {
        uint32_t result = UINT32_MAX;
        for (size_t node_pos = 0; node_pos < nodesInfo.size(); ++node_pos) {
          const auto& labels = nodesInfo[node_pos].nodeLabels;
          if (std::find(labels.begin(), labels.end(), table_id) == labels.end())
            continue;
          if (result != UINT32_MAX) {
            THROW_RUNTIME_ERROR("PatternMaterializedIndex: derived REL FILL '" +
                                tableName + "' has an ambiguous " + endpoint +
                                " endpoint in PatternIR");
          }
          result = static_cast<uint32_t>(node_pos);
        }
        if (result == UINT32_MAX) {
          THROW_RUNTIME_ERROR("PatternMaterializedIndex: derived REL FILL '" +
                              tableName + "' cannot resolve its " + endpoint +
                              " endpoint in PatternIR");
        }
        return result;
      };
      anchor_src_pos_ = findEndpointByUniqName(aux.getSrcNodeUniqName());
      if (anchor_src_pos_ == UINT32_MAX) {
        anchor_src_pos_ = findUniqueEndpoint(aux.getSrcTableId(), "source");
      }
      anchor_dst_pos_ = findEndpointByUniqName(aux.getDstNodeUniqName());
      if (anchor_dst_pos_ == UINT32_MAX) {
        anchor_dst_pos_ =
            findUniqueEndpoint(aux.getDstTableId(), "destination");
      }
    }
    if (anchor_src_pos_ >= numNodes || anchor_dst_pos_ >= numNodes) {
      THROW_RUNTIME_ERROR("PatternMaterializedIndex: REL FILL '" + tableName +
                          "' resolved invalid anchor node positions");
    }
    if (targetColumns.empty() && !isPropertyFreeDerivedRel) {
      THROW_RUNTIME_ERROR("PatternMaterializedIndex: REL FILL '" + tableName +
                          "' has no target columns");
    }
  }

  // Match the Cypher FILL target used by the benchmark. A derived relation
  // such as BI4_MESSAGE_COUNT is written as FILL BI4_MESSAGE_COUNT(): its
  // aggregate output columns belong to the newly-created relation, but are
  // not property arguments in the FILL target. Existing node/edge property
  // indexes retain their explicit target columns (for example
  // PERSON(countryName) and KNOWS(weight)).
  const bool target_has_explicit_columns =
      fill_type_ == static_cast<uint8_t>(FillEntryType::NODE) ||
      anchor_edge_pos_ != UINT32_MAX;
  initializeTargetName(target_has_explicit_columns);

  // --- Parse aggregate column metadata ---
  for (size_t ci = 0; ci < indexColumnInfos.size(); ++ci) {
    const auto& info = indexColumnInfos[ci];
    AggregateColumnInfo col{};
    col.sourceNodePos =
        fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)
            ? anchor_pos_
            : anchor_src_pos_;
    col.sourcePropId = kSourcePropIsOid;
    col.sourceLabel = node_labels_[col.sourceNodePos];

    if (ci < targetColumns.size() && !targetColumns[ci].empty()) {
      col.targetPropName = targetColumns[ci];
      if (fill_type_ == static_cast<uint8_t>(FillEntryType::NODE)) {
        auto* anchorSchema = schema.get_vertex_schema(anchor_label_).get();
        col.targetPropId = anchorSchema->get_property_index(targetColumns[ci]);
      } else {
        col.targetPropId = -1;  // REL FILL uses targetPropName for edge access
      }
    } else {
      col.targetPropId = -1;
    }

    if (info->columnType == IndexColumnType::NODE_AGGREGATE) {
      auto* nodeAgg =
          dynamic_cast<const catalog::NodeAggregationIndexColnumInfo*>(
              info.get());
      if (nodeAgg != nullptr) {
        std::string funcName = nodeAgg->aggregateFuncName;
        std::transform(
            funcName.begin(), funcName.end(), funcName.begin(),
            [](unsigned char c) { return static_cast<char>(std::toupper(c)); });
        col.funcType = (funcName == "COUNT" || funcName == "MAX_GROUP_COUNT")
                           ? AggregateFuncType::kCount
                       : funcName == "MIN" ? AggregateFuncType::kMin
                       : funcName == "MAX" ? AggregateFuncType::kMax
                                           : AggregateFuncType::kSum;
        // Defense-in-depth: binder should have already rejected unsupported
        // aggregates, but verify here to prevent silent corruption.
        if (funcName != "COUNT" && funcName != "SUM" && funcName != "MIN" &&
            funcName != "MAX" && funcName != "MAX_GROUP_COUNT") {
          THROW_RUNTIME_ERROR(
              std::string("Unsupported aggregate function '") +
              nodeAgg->aggregateFuncName +
              "' in FILL index.");
        }

        if (funcName == "MAX_GROUP_COUNT") {
          if (indexColumnInfos.size() != 1 || nodeAgg->nodeUniqueNames.size() != 1)
            THROW_RUNTIME_ERROR("Invalid MAX_GROUP_COUNT metadata");
          auto group = pattern_ir_.nodeUniqNameToPos.find(nodeAgg->nodeUniqueNames[0]);
          if (group == pattern_ir_.nodeUniqNameToPos.end())
            THROW_RUNTIME_ERROR("Missing MAX_GROUP_COUNT subgroup node");
          grouped_count_node_pos_ = static_cast<uint32_t>(group->second);
        }

        if (!nodeAgg->nodeUniqueNames.empty()) {
          auto it =
              pattern_ir_.nodeUniqNameToPos.find(nodeAgg->nodeUniqueNames[0]);
          col.sourceNodePos = (it != pattern_ir_.nodeUniqNameToPos.end())
                                  ? static_cast<uint32_t>(it->second)
                                  : 0;
        } else if (!nodeAgg->nodeUnique.empty()) {
          for (size_t ni = 0; ni < numNodes; ++ni) {
            if (nodesInfo[ni].uniqName == nodeAgg->nodeUnique) {
              col.sourceNodePos = static_cast<uint32_t>(ni);
              break;
            }
          }
        }
        if (col.sourceNodePos >= node_labels_.size()) {
          col.sourceNodePos = anchor_pos_;
        }
        col.sourceLabel = node_labels_[col.sourceNodePos];

        if (!nodeAgg->propertyName.empty()) {
          try {
            col.sourcePropId = schema.get_vertex_schema(col.sourceLabel)
                                   ->get_property_index(nodeAgg->propertyName);
          } catch (const std::exception&) {
            col.sourcePropId = kSourcePropIsOid;
          }
        } else {
          col.sourcePropId = kSourcePropIsOid;
          parseNameTemplateForLabelCheck(nodeAgg->nameTemplate,
                                         nodeAgg->nodeUniqueNames, *info, col);
        }

        // Resolve target and source DataTypes for type-aware arithmetic.
        if (col.targetPropId >= 0) {
          auto types = schema.get_vertex_properties_id(anchor_label_);
          if (static_cast<size_t>(col.targetPropId) < types.size()) {
            col.targetType = types[col.targetPropId];
          }
        }
        if (col.sourcePropId >= 0) {
          auto srcTypes = schema.get_vertex_properties_id(col.sourceLabel);
          if (static_cast<size_t>(col.sourcePropId) < srcTypes.size()) {
            col.sourceType = srcTypes[col.sourcePropId];
          }
        }

        // Serialized aggregate argument AST (null for legacy catalogs).
        col.astExpr = nodeAgg->aggregateArgExpr;
      }
    } else if (info->columnType == IndexColumnType::REL_AGGREGATE) {
      auto* relAgg =
          dynamic_cast<const catalog::RelIndexColnumInfo*>(info.get());
      if (relAgg != nullptr) {
        if (!relAgg->aggregateFuncName.empty()) {
          // Explicit function name stored alongside the AST (post-migration).
          std::string funcName = relAgg->aggregateFuncName;
          std::transform(funcName.begin(), funcName.end(), funcName.begin(),
                         [](unsigned char c) {
                           return static_cast<char>(std::toupper(c));
                         });
          col.funcType = (funcName == "COUNT" || funcName == "COUNT_STAR" ||
                          funcName == "COUNT_DISTINCT")
                             ? AggregateFuncType::kCount
                         : funcName == "MIN" ? AggregateFuncType::kMin
                         : funcName == "MAX" ? AggregateFuncType::kMax
                                             : AggregateFuncType::kSum;
          if (funcName == "COUNT_DISTINCT") {
            if (anchor_edge_pos_ != UINT32_MAX || indexColumnInfos.size() != 1 || relAgg->nodeUniqueNames.size() != 1)
              THROW_RUNTIME_ERROR("COUNT_DISTINCT neighborhood maintenance requires one derived node count");
            distinct_count_node_pos_ = static_cast<uint32_t>(pattern_ir_.nodeUniqNameToPos.at(relAgg->nodeUniqueNames[0]));
            // COUNT of a mandatory node is positive exactly when a group
            // exists, so this visible count also governs edge lifecycle.
            row_count_column_ = col.targetPropName;
          }
        } else {
          // Legacy: derive from the nameTemplate substring.
          std::string tmpl = relAgg->nameTemplate;
          std::transform(tmpl.begin(), tmpl.end(), tmpl.begin(),
                         [](unsigned char c) {
                           return static_cast<char>(std::toupper(c));
                         });
          col.funcType = (tmpl.find("COUNT") != std::string::npos)
                             ? AggregateFuncType::kCount
                             : AggregateFuncType::kSum;
        }

        if (!relAgg->nodeUniqueNames.empty()) {
          auto it =
              pattern_ir_.nodeUniqNameToPos.find(relAgg->nodeUniqueNames[0]);
          col.sourceNodePos = (it != pattern_ir_.nodeUniqNameToPos.end())
                                  ? static_cast<uint32_t>(it->second)
                                  : anchor_src_pos_;
        } else {
          col.sourceNodePos = anchor_src_pos_;
        }
        col.sourcePropId = kSourcePropIsOid;
        col.sourceLabel = node_labels_[col.sourceNodePos];
        parseNameTemplateForLabelCheck(relAgg->nameTemplate,
                                       relAgg->nodeUniqueNames, *info, col);

        // Resolve target DataType for REL_AGGREGATE columns.
        if (!col.targetPropName.empty()) {
          for (const auto& lp : anchor_label_pairs_) {
            auto eTypes = schema.get_edge_properties_id(lp.first, lp.second,
                                                        anchor_edge_label_);
            auto* eSchema =
                schema.get_edge_schema(lp.first, lp.second, anchor_edge_label_)
                    .get();
            if (eSchema) {
              int propIdx = eSchema->get_property_index(col.targetPropName);
              if (propIdx >= 0 &&
                  static_cast<size_t>(propIdx) < eTypes.size()) {
                col.targetType = eTypes[propIdx];
                col.targetPropId = propIdx;
                break;
              }
            }
          }
        }

        // Serialized aggregate argument AST (null for legacy catalogs).
        col.astExpr = relAgg->aggregateArgExpr;
      }
    } else if (info->columnType ==
               IndexColumnType::REL_COMPUATION_WITH_AGGREGATION) {
      auto* relComp =
          dynamic_cast<const catalog::RelComputationWithAggreColumnInfo*>(
              info.get());
      if (relComp != nullptr) {
        col.isFinalizer = relComp->finalizerExpr != nullptr;
        col.funcType = AggregateFuncType::kSum;
        if (!relComp->nodeUniqueNames.empty()) {
          auto it =
              pattern_ir_.nodeUniqNameToPos.find(relComp->nodeUniqueNames[0]);
          col.sourceNodePos = (it != pattern_ir_.nodeUniqNameToPos.end())
                                  ? static_cast<uint32_t>(it->second)
                                  : anchor_src_pos_;
        } else {
          col.sourceNodePos = anchor_src_pos_;
        }
        col.sourcePropId = kSourcePropIsOid;
        col.sourceLabel = node_labels_[col.sourceNodePos];
        parseNameTemplateForLabelCheck(relComp->nameTemplate,
                                       relComp->nodeUniqueNames, *info, col);

        // Resolve target DataType for REL_COMPUATION_WITH_AGGREGATION columns.
        if (!col.targetPropName.empty()) {
          for (const auto& lp : anchor_label_pairs_) {
            auto* eSchema =
                schema.get_edge_schema(lp.first, lp.second, anchor_edge_label_)
                    .get();
            if (eSchema) {
              int propIdx = eSchema->get_property_index(col.targetPropName);
              if (propIdx >= 0) {
                auto eTypes = schema.get_edge_properties_id(lp.first, lp.second,
                                                            anchor_edge_label_);
                if (static_cast<size_t>(propIdx) < eTypes.size()) {
                  col.targetType = eTypes[propIdx];
                  col.targetPropId = propIdx;
                  break;
                }
              }
            }
          }
        }

        // Serialized scalar-expression AST. Non-null implies an
        // aggregate-free tree (conversion fails fast at FILL creation when
        // aggregates are embedded); evaluated per tuple as a kSum column.
        col.astExpr = relComp->astExpr;
        col.finalizerExpr = relComp->finalizerExpr;
        col.finalizerStatePropName = relComp->stateTargetColumn;
        if (col.isFinalizer) {
          bool stateFound = false;
          for (const auto& lp : anchor_label_pairs_) {
            auto* edgeSchema =
                schema.get_edge_schema(lp.first, lp.second, anchor_edge_label_)
                    .get();
            if (edgeSchema == nullptr)
              continue;
            const int stateProp =
                edgeSchema->get_property_index(col.finalizerStatePropName);
            if (stateProp < 0)
              continue;
            const auto edgeTypes = schema.get_edge_properties_id(
                lp.first, lp.second, anchor_edge_label_);
            if (static_cast<size_t>(stateProp) < edgeTypes.size()) {
              col.finalizerStateType = edgeTypes[stateProp];
              stateFound = true;
              break;
            }
          }
          if (!stateFound) {
            THROW_RUNTIME_ERROR(
                "PatternMaterializedIndex: finalized aggregate state column '" +
                col.finalizerStatePropName + "' is missing from " +
                aux.getTableName());
          }
        }
      }
    } else {
      continue;  // NODE_PROPERTY / REL_PROPERTY — handled by VertexPushdown
    }

    const bool exactHalfState = col.targetType == DataTypeId::kDouble &&
        col.funcType == AggregateFuncType::kSum && col.astExpr &&
        IsExactHalfIntegerAst(*col.astExpr);
    if (col.funcType != AggregateFuncType::kMin &&
        col.funcType != AggregateFuncType::kMax &&
        col.targetType != DataTypeId::kInt32 &&
        col.targetType != DataTypeId::kInt64 &&
        !(col.isFinalizer && col.targetType == DataTypeId::kDouble) &&
        !exactHalfState) {
      THROW_RUNTIME_ERROR(
          "FILL index '" + aux.getTableName() + "' has unsupported floating "
          "or unsigned aggregate state. Rebuild this legacy definition from "
          "the source graph using a supported signed-integer contract before "
          "reading or updating its materialized values.");
    }
    if (col.funcType == AggregateFuncType::kSum && !col.isFinalizer &&
        col.astExpr == nullptr && col.sourcePropId == kSourcePropIsOid &&
        col.labelCheckNodePos.empty()) {
      const auto& primaryKey = schema.get_vertex_primary_key(col.sourceLabel);
      if (primaryKey.size() != 1) {
        THROW_RUNTIME_ERROR(
            "FILL legacy SUM source has no unique numeric key type; rebuild "
            "the index from the source graph before reading or updating it.");
      }
      col.sourceType = std::get<0>(primaryKey.front()).id();
    }
    if (col.funcType == AggregateFuncType::kSum && !col.isFinalizer &&
        col.astExpr == nullptr &&
        (!col.labelCheckNodePos.empty() ||
         col.sourceType != col.targetType)) {
      THROW_RUNTIME_ERROR(
          "FILL index '" + aux.getTableName() +
          "' has a legacy floating or differently sized SUM contribution. "
          "Rebuild its materialized values using a signed-integer SUM with "
          "matching source and target widths before reading or updating it.");
    }
    col.wrapsSignedArithmetic =
        col.funcType == AggregateFuncType::kSum && !col.isFinalizer &&
        aux.getAggregateNumericContract() ==
            catalog::FillAggregateNumericContract::SIGNED_INTEGER_WRAP;

    if (!row_count_column_.empty() && col.targetPropName == row_count_column_) {
      row_count_column_index_ = aggregate_columns_.size();
    }
    aggregate_columns_.push_back(std::move(col));
  }

  if (!row_count_column_.empty() && !row_count_column_index_) {
    THROW_RUNTIME_ERROR(
        "FILL hidden row-count column is missing from aggregate metadata");
  }

  for (const auto& name : aux.getPresenceColumns()) {
    if (fill_type_ != static_cast<uint8_t>(FillEntryType::NODE) ||
        !row_count_column_index_) {
      THROW_RUNTIME_ERROR("FILL presence output requires a node group row count");
    }
    auto nodeSchema = schema.get_vertex_schema(anchor_label_);
    const int property = nodeSchema->get_property_index(name);
    if (property < 0 || schema.get_vertex_properties_id(anchor_label_)[property] !=
                            DataTypeId::kBoolean) {
      THROW_RUNTIME_ERROR("FILL presence output must reference a BOOL property");
    }
    const auto& defaults = nodeSchema->get_default_property_values();
    presence_prop_ids_.push_back(property);
    // Primitive BOOL storage uses false for an omitted default. Existing
    // true defaults must survive group disappearance just like a fresh FILL.
    presence_defaults_.push_back(
        static_cast<size_t>(property) < defaults.size() &&
                defaults[property].type() == DataTypeId::kBoolean
            ? defaults[property] : Property::from_bool(false));
  }

  if ((!exists_predicates_.empty() || !presence_prop_ids_.empty()) &&
      std::any_of(pattern_ir_.relsInfo.begin(), pattern_ir_.relsInfo.end(),
                  [](const auto& rel) {
                    return rel.relType != common::QueryRelType::NON_RECURSIVE;
                  })) {
    THROW_RUNTIME_ERROR("FILL existential/presence maintenance requires fixed-hop outer relationships");
  }

  buildTraversalPlans();
  buildNodeTraversalPlans();
  buildAstRuntime(schema);
  prepareUniqueWalk(aux);
  if (!grouped_count_node_pos_ && !distinct_count_node_pos_) buildAnchoredRuntime(aux, schema, planner);
}

// ---------------------------------------------------------------------------
// parseNameTemplateForLabelCheck
// ---------------------------------------------------------------------------

void PatternMaterializedIndex::parseNameTemplateForLabelCheck(
    const std::string& nameTemplate,
    const std::vector<std::string>& nodeUniqueNames,
    const catalog::IndexColnumInfo& /*colInfo*/, AggregateColumnInfo& aggCol) {
  // The nameTemplate uses {} placeholders, e.g.:
  //   SUM(CASE {} IS NOT NULL WHEN TRUE THEN CASE (label({}) = 'POST' OR
  //   label({}) = 'POST') WHEN TRUE THEN 1.0 ELSE 0.5 END ELSE 0.0 END)
  // Each {} corresponds to nodeUniqueNames[i].  Count {} occurrences to map
  // label({}) back to the correct pattern node via uniqName lookup.

  std::string::size_type pos = 0;
  while ((pos = nameTemplate.find("label(", pos)) != std::string::npos) {
    // Count how many {} appear before this label( position.
    size_t localBraceIdx = 0;
    for (size_t bi = 0; bi < pos; ++bi) {
      if (nameTemplate[bi] == '{' && bi + 1 < nameTemplate.size() &&
          nameTemplate[bi + 1] == '}') {
        ++localBraceIdx;
      }
    }

    if (localBraceIdx < nodeUniqueNames.size()) {
      auto nodeIt =
          pattern_ir_.nodeUniqNameToPos.find(nodeUniqueNames[localBraceIdx]);
      if (nodeIt == pattern_ir_.nodeUniqNameToPos.end()) {
        pos = nameTemplate.find(')', pos + 6);
        if (pos == std::string::npos)
          break;
        ++pos;
        continue;
      }
      uint32_t nodePos = static_cast<uint32_t>(nodeIt->second);
      aggCol.labelCheckNodePos.push_back(nodePos);
      aggCol.labelCheckAllLabels.push_back(node_all_labels_[nodePos]);
    }

    // Extract label value from = 'VALUE'.
    auto parenEnd = nameTemplate.find(')', pos + 6);
    if (parenEnd == std::string::npos)
      break;
    auto eqPos = nameTemplate.find('=', parenEnd);
    if (eqPos != std::string::npos) {
      auto quoteStart = nameTemplate.find('\'', eqPos);
      if (quoteStart != std::string::npos) {
        auto quoteEnd = nameTemplate.find('\'', quoteStart + 1);
        if (quoteEnd != std::string::npos) {
          aggCol.labelCheckValue.push_back(
              nameTemplate.substr(quoteStart + 1, quoteEnd - quoteStart - 1));
          pos = quoteEnd + 1;
          continue;
        }
      }
    }
    aggCol.labelCheckValue.push_back("");
    pos = parenEnd + 1;
  }

  auto thenPos = nameTemplate.find("THEN");
  if (thenPos != std::string::npos) {
    size_t numPos = thenPos + 4;
    aggCol.labelMatchContrib = parseDoubleAt(nameTemplate, numPos);
  }

  auto elsePos = nameTemplate.find("ELSE");
  if (elsePos != std::string::npos) {
    size_t numPos = elsePos + 4;
    aggCol.labelDefaultContrib = parseDoubleAt(nameTemplate, numPos);
  }
}

}  // namespace neug
