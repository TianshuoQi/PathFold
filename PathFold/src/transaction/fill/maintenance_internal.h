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
// Internal to the FILL maintenance component (R6a): shared helpers and the
// runtime structs of PatternMaterializedIndex. Not a public header.
#pragma once

#include "neug/compiler/catalog/catalog_entry/rel_group_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/execution/common/edge_identity.h"
#include "neug/transaction/fill_index_maintenance.h"
#include "neug/transaction/fill_maintenance_profiler.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdlib>
#include <deque>
#include <functional>
#include <map>
#include <mutex>
#include <optional>
#include <queue>
#include <regex>
#include <set>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include "parallel-hashmap/parallel_hashmap/btree.h"
#include "parallel-hashmap/parallel_hashmap/phmap.h"

#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_expr_converter.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/rel_table_catalog_entry.h"
#include "neug/compiler/catalog/catalog_entry/table_catalog_entry.h"
#include "neug/compiler/common/constants.h"
#include "neug/compiler/common/pattern_ir.h"
#include "neug/compiler/common/serializer/buffered_serializer.h"
#include "neug/compiler/planner/gopt_planner.h"
#include "neug/compiler/planner/graph_planner.h"
#include "neug/execution/common/columns/edge_columns.h"
#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/columns/vertex_columns.h"
#include "neug/execution/common/context.h"
#include "neug/execution/common/params_map.h"
#include "neug/execution/common/types/value.h"
#include "neug/execution/execute/pipeline.h"
#include "neug/execution/execute/plan_parser.h"
#include "neug/execution/expression/expr.h"
#include "neug/execution/utils/opr_timer.h"
#include "neug/execution/utils/pb_parse_utils.h"
#include "neug/fill/config.h"
#include "neug/generated/proto/plan/expr.pb.h"
#include "neug/storages/csr/generic_view_utils.h"
#include "neug/storages/graph/graph_interface.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/storages/graph/schema.h"
#include "neug/transaction/embedded_transaction.h"
#include "neug/transaction/update_transaction.h"
#include "neug/utils/integer_arithmetic.h"
#include "neug/utils/serialization/in_archive.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;

namespace fill_detail {}
using namespace fill_detail;

namespace fill_detail {

// This deliberately recognizes one complete source-query grammar.  A new
// projection, predicate, path bound, or aggregate must use the ordinary source
// refresh until it has its own proof.  Whitespace outside literals is ignored;
// whitespace inside the timestamp and language literals is significant.
struct ReplyTreeCountProof {
  int64_t length_limit;
  int64_t created_after;
  std::vector<std::string> languages;
  bool nonempty_content;
  std::string person_label, comment_label, post_label;
  std::string creator_label, reply_label;
  std::string content_property, length_property, date_property,
      language_property;
};

void RunCountWorkers(size_t count, const std::function<void(size_t)>& function);
// Workers of the sorted-run and ROOT_POST climb pools: the machine's hardware
// threads, capped by NEUG_FILL_MAINTENANCE_MAX_THREADS (Exp-4 single thread).
size_t MaintenancePoolThreads();

label_t resolveVertexLabel(common::oid_t tableID,
                           const catalog::Catalog& catalog,
                           transaction::Transaction* txn, const Schema& schema);

label_t resolveEdgeLabel(common::oid_t tableID, const catalog::Catalog& catalog,
                         transaction::Transaction* txn, const Schema& schema);

// Sentinel: invalid (unbound) vid in a derivation.
constexpr vid_t kInvalidVid = std::numeric_limits<vid_t>::max();

std::vector<label_t> resolveAllNodeLabels(const common::NodeInfo& nodeInfo,
                                          const catalog::Catalog& catalog,
                                          transaction::Transaction* txn,
                                          const Schema& schema);

Property TypedAdd(const Property& cur, const Property& contrib, int64_t sign,
                  DataTypeId targetType, bool wrappingSum = false);

void ValidateStoredAggregateCount(
    const std::string& target,
    const PatternMaterializedIndex::AggregateColumnInfo& column,
    const Property& current, const Property& contribution, int64_t sign,
    const Property& value, vid_t anchorSrc, vid_t anchorDst = kInvalidVid);

bool IsNumericZero(const Property& value);

}  // namespace fill_detail

// ===========================================================================
// PatternMaterializedIndex
// ===========================================================================

// ---------------------------------------------------------------------------
// AST evaluation runtime (kept out of the header to avoid execution-layer
// includes there).
// ---------------------------------------------------------------------------

// Parsed (unbound) expression trees, index-aligned with aggregate_columns_:
// non-null only for SUM columns that carry a serialized AST.
struct PatternMaterializedIndex::AstRuntime {
  std::vector<std::unique_ptr<execution::ExprBase>> trees;
  std::vector<std::unique_ptr<execution::ExprBase>> finalizer_trees;
  std::unique_ptr<execution::ExprBase> predicate_tree;
  std::unique_ptr<execution::ExprBase> recursive_edge_predicate;
  std::set<size_t> unique_path_occurrences;
};

// Graph-derived support state for a directed two-hop count. Entries cache a
// middle vertex's degree or the endpoint of one physical edge;
// parallel/multi-endpoint neighborhoods keep using CSR traversal. This is not
// a cache of update batches. Mutations invalidate table epochs; rollback clears
// the entire cache. Edge totals detect a pre-delete notification whose physical
// write has not completed yet (including nested maintenance callbacks).
struct PatternMaterializedIndex::DirectedCountCache {
  static constexpr uint32_t unknown = std::numeric_limits<uint32_t>::max();
  static constexpr uint32_t multiple = unknown - 1;
  static constexpr uint32_t empty = unknown - 2;
  struct Entries {
    EdgeTableSubscription table;
    bool degree;
    size_t domain, edgeCount;
    uint32_t epoch = 1;
    std::unique_ptr<std::atomic<uint64_t>[]> values;
    Entries(EdgeTableSubscription t, bool d, size_t n, size_t e)
        : table(t),
          degree(d),
          domain(n),
          edgeCount(e),
          values(std::make_unique<std::atomic<uint64_t>[]>(n)) {
      for (size_t i = 0; i < n; ++i)
        values[i].store(0, std::memory_order_relaxed);
    }
    void invalidate() {
      if (++epoch == 0) {
        for (size_t i = 0; i < domain; ++i)
          values[i].store(0, std::memory_order_relaxed);
        epoch = 1;
      }
    }
  };
  std::map<std::pair<size_t, label_t>, std::shared_ptr<Entries>> entries;
  size_t bytes = 0;
  std::shared_ptr<Entries> get(PropertyGraph& graph, size_t hop, label_t middle,
                               EdgeTableSubscription table, bool degree) {
    const auto key = std::pair(hop, middle);
    const auto domain = graph.LidNum(middle);
    const auto edgeCount =
        graph.EdgeNum(table.src_label, table.edge_label, table.dst_label);
    auto found = entries.find(key);
    if (found != entries.end()) {
      if (found->second->domain == domain && found->second->table == table &&
          found->second->degree == degree) {
        if (found->second->edgeCount != edgeCount) {
          found->second->invalidate();
          found->second->edgeCount = edgeCount;
        }
        return found->second;
      }
      bytes -= found->second->domain * sizeof(uint64_t);
      entries.erase(found);
    }
    const size_t requested = size_t(domain) * sizeof(uint64_t);
    if (requested > (size_t{512} << 20) - bytes)
      return nullptr;
    auto value = std::make_shared<Entries>(table, degree, domain, edgeCount);
    entries.emplace(key, value);
    bytes += requested;
    if (neug::fill::env(neug::fill::Flag::FillMaintenanceProfile))
      LOG(INFO) << "DirectedCountCache allocated_bytes=" << bytes
                << " entries=" << domain;
    return value;
  }
};

// Per-pipeline runtime input for the ownership filter injected between the
// anchored MATCH segment and its contribution Project + GroupBy tail. Each
// worker owns a distinct state object, while all states point at the same
// immutable changed-edge map for one logical batch.
struct AnchoredOwnershipFilterState {
  std::shared_ptr<const EdgeOwnershipMap> changedEdges;
};

// One compiled query-pipeline variant per event-cardinality bucket. The
// initial Context supplies the event relation and its logical endpoints; the
// physical plan therefore contains only operators for the remaining MATCH.
struct PatternMaterializedIndex::AnchoredRuntime {
  struct Variant {
    uint64_t maxBatchRows{0};
    int32_t eventSrcAlias{-1};
    int32_t eventDstAlias{-1};
    int32_t eventRelAlias{-1};
    std::vector<int32_t> nodeAliases;
    std::vector<int32_t> relAliases;
    execution::ContextMeta inputMeta;
    execution::Pipeline pipeline;
    std::optional<execution::MaintenanceInputContract> inputContract;
    std::mutex executeMutex;
    std::atomic<bool> disabled{false};

    // Non-null for repeated-label variants. The pipeline contains an
    // AnchoredOwnershipFilterOpr bound to this state immediately before its
    // partial aggregation tail.
    std::shared_ptr<AnchoredOwnershipFilterState> ownershipState;

    // Dedicated pipeline instance per maintenance worker, parsed from the
    // same physical plan. Parallel batch dispatch assigns slice i to
    // instance i, so every instance is used by at most one thread at a time
    // and needs no mutex. The primary pipeline stays exclusive to the
    // serial path (executeMutex).
    std::vector<execution::Pipeline> workerPipelines;
    std::vector<std::shared_ptr<AnchoredOwnershipFilterState>>
        workerOwnershipStates;

    // Phase E: the physical pipeline ends with a contribution Project +
    // GroupBy. partialAliases is indexed by aggregate_columns_ position:
    // the GroupBy output alias of that column's partial SUM, or -1 when the
    // column is not pushed down (finalizers) and must be recomputed by the
    // writeback stage. keyColumnCount is 1 (NODE FILL anchor vertex) or 2
    // (REL FILL derived-relationship endpoints); keyAliases[i] names the
    // GroupBy output vertex column of key component i.
    bool aggregated{false};
    // [merge] No ownership filter, vertex group keys, no predicate and
    // pairwise distinct non-recursive relationship labels: the result
    // cannot observe relationship identity (ScopedIncomingEdgeIdentityElision).
    bool edgeIdentityUnobserved{false};
    std::vector<int32_t> partialAliases;
    int32_t keyColumnCount{0};
    int32_t keyAliases[2]{-1, -1};

    // Degree-count shortcut mirroring the engine's fused COUNT build path:
    // for a two-node/single-rel, predicate-free, COUNT-only NODE FILL the
    // per-target contribution of one event edge is exactly ±1 on the anchor
    // endpoint, so matching skips the pipeline entirely and counts endpoints
    // directly. anchorIsEventSrc selects the logical event endpoint that is
    // the anchor node.
    bool degreeFastPath{false};
    bool anchorIsEventSrc{false};

    Variant(uint64_t maxBatchRows, int32_t eventSrcAlias, int32_t eventDstAlias,
            int32_t eventRelAlias, std::vector<int32_t> nodeAliases,
            std::vector<int32_t> relAliases, execution::ContextMeta inputMeta,
            execution::Pipeline pipeline)
        : maxBatchRows(maxBatchRows),
          eventSrcAlias(eventSrcAlias),
          eventDstAlias(eventDstAlias),
          eventRelAlias(eventRelAlias),
          nodeAliases(std::move(nodeAliases)),
          relAliases(std::move(relAliases)),
          inputMeta(std::move(inputMeta)),
          pipeline(std::move(pipeline)) {}
  };

  struct OccurrencePlan {
    bool requiresOwnership{false};
    std::vector<std::unique_ptr<Variant>> variants;
    // Observed grouped rows per changed edge, shared by batch-size variants.
    // This only chooses worker count; it never changes the derivation plan.
    std::atomic<size_t> groupedRowsPerEvent{1};
  };

  // Indexed exactly like traversal_plans_. A null entry uses the established
  // hand-written matcher.
  std::vector<std::unique_ptr<OccurrencePlan>> occurrences;
};

struct PatternMaterializedIndex::SourceRuntime {
  struct GeneralExtremumColumn {
    size_t aggregateColumn;
    bool minimum;
    DataTypeId valueType;
    int targetProperty;
  };
  // Uses the catalog's generic pattern matcher to enumerate only derivations
  // containing a changed edge. The source query remains the deletion fallback
  // for a key whose stored extremum was actually removed.
  struct GeneralNodeExtremum {
    std::unique_ptr<PatternMaterializedIndex> matcher;
    size_t aggregateColumn;
    bool minimum;
    DataTypeId valueType;
    int targetProperty, presenceProperty;
    std::map<vid_t, Property> pending;
    std::vector<GeneralExtremumColumn> extraColumns;
    std::map<vid_t, std::map<size_t, Property>> extraPending;
  };
  std::optional<GeneralNodeExtremum> generalNodeExtremum;
  struct GeneralRelExtremum {
    std::unique_ptr<PatternMaterializedIndex> matcher;
    size_t aggregateColumn;
    bool minimum;
    label_t source, destination;
    DataTypeId valueType;
    int targetProperty, presenceProperty;
    std::map<uint64_t, Property> pending;
    std::vector<GeneralExtremumColumn> extraColumns;
    std::map<uint64_t, std::map<size_t, Property>> extraPending;
  };
  std::optional<GeneralRelExtremum> generalRelExtremum;
  struct DirectNodeExtremum {
    struct Hop {
      label_t edge, source, destination;
    };
    label_t edge, source, destination, valueLabel;
    bool anchorIsSource, minimum;
    DataTypeId valueType;
    int valueProperty, targetProperty, presenceProperty;
    std::map<vid_t, Property> pending;
    std::optional<Hop> secondHop;
    bool valueOnEdge = false;
  };
  std::optional<DirectNodeExtremum> directNodeExtremum;
  struct StudyPairCountMin {
    label_t person, university, knows, study;
    int yearProperty, countProperty, minProperty, rowProperty;
    phmap::flat_hash_set<uint64_t> pendingPairs;
    phmap::flat_hash_set<uint64_t> dirtyMinPairs;
    phmap::flat_hash_map<uint64_t, double> insertedMinCandidates;
    std::set<std::tuple<vid_t, vid_t, int32_t>> changedStudyEdges;
    void clearPending() {
      pendingPairs.clear();
      dirtyMinPairs.clear();
      insertedMinCandidates.clear();
      changedStudyEdges.clear();
    }
  };
  std::optional<StudyPairCountMin> studyPairCountMin;
  // GOptPlanner::SourceDependencies::EndpointPairJoin bound to physical
  // tables. pendingPairs holds (source << 32 | destination) key pairs.
  struct EndpointPairJoin {
    struct Hop {
      label_t edge, source, destination;
      bool forward;
    };
    label_t source, destination, edge;
    std::vector<Hop> chains[2];
    label_t ends[2];
    std::string endProperties[2];
    std::vector<std::string> values;
    // Per target property: index into values, -1 row count, -2 default.
    std::vector<int> valueOf;
    phmap::flat_hash_set<uint64_t> pendingPairs;
  };
  std::optional<EndpointPairJoin> endpointPairJoin;
  struct SparseDateWindow {
    label_t forum, post, comment, person, container, reply, creator;
    int64_t from, through;
    std::string dateProperty, valueProperty;
    std::vector<std::tuple<label_t, label_t, label_t>> replyTables;
    phmap::flat_hash_set<vid_t> seedPosts;
    bool noInteraction = false;
    bool cacheReady = false;
  };
  std::optional<SparseDateWindow> sparseDateWindow;
  bool initializeSparseDateWindowNoInteraction(PropertyGraph& graph,
                                               timestamp_t ts) {
    if (!sparseDateWindow)
      return false;
    auto& proof = *sparseDateWindow;
    const auto schema = graph.schema().get_vertex_schema(proof.forum);
    const auto property = schema->get_property_index(proof.dateProperty);
    const auto column = graph.GetVertexPropertyColumn(proof.forum, property);
    const auto* dates = dynamic_cast<DateTimeColumn*>(column.get());
    if (!dates)
      return false;
    phmap::flat_hash_set<vid_t> seeds;
    const auto postDomain = graph.LidNum(proof.post);
    std::vector<vid_t> seedPosts;
    const auto containers = graph.GetGenericOutgoingGraphView(
        proof.forum, proof.post, proof.container, ts);
    bool valid = true;
    graph.GetVertexSet(proof.forum, ts).foreach_vertex([&](vid_t forum) {
      if (forum >= dates->size()) {
        valid = false;
        return;
      }
      if (column->get_prop(forum).type() == DataTypeId::kEmpty)
        return;
      const auto created = dates->get_view(forum).milli_second;
      if (created < proof.from || created > proof.through)
        return;
      for (auto post : containers.get_edges(forum)) {
        if (post >= postDomain) {
          valid = false;
          return;
        }
        if (seeds.insert(post).second)
          seedPosts.push_back(post);
      }
    });
    if (!valid)
      return false;
    proof.seedPosts = std::move(seeds);
    // If no eligible POST has an incident REPLYOF edge, no message can both
    // reach one through REPLYOF*0.. and participate in the separate one-hop
    // interaction. This is only a zero-result proof; any non-isolated seed
    // falls back to the ordinary source query.
    for (const auto& [source, destination, edge] : proof.replyTables) {
      if (source == proof.post) {
        const auto outgoing =
            graph.GetGenericOutgoingGraphView(source, destination, edge, ts);
        for (auto post : seedPosts)
          if (count_visible_neighbors(outgoing.get_edges(post)))
            return false;
      }
      if (destination == proof.post) {
        const auto incoming =
            graph.GetGenericIncomingGraphView(destination, source, edge, ts);
        for (auto post : seedPosts)
          if (count_visible_neighbors(incoming.get_edges(post)))
            return false;
      }
    }
    return true;
  }
  bool sparseDateWindowBatchCannotCreateInteraction(
      PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes) {
    if (!sparseDateWindow || !sparseDateWindow->cacheReady ||
        !sparseDateWindow->noInteraction)
      return false;
    auto& proof = *sparseDateWindow;
    const auto forumSchema = graph.schema().get_vertex_schema(proof.forum);
    const auto dateProperty =
        forumSchema->get_property_index(proof.dateProperty);
    const auto dates = graph.GetVertexPropertyColumn(proof.forum, dateProperty);
    const auto* dateColumn = dynamic_cast<DateTimeColumn*>(dates.get());
    if (!dateColumn) {
      proof.noInteraction = false;
      return false;
    }
    auto incidentReply = [&](vid_t post) {
      for (const auto& [source, destination, edge] : proof.replyTables) {
        if (source == proof.post) {
          const auto out =
              graph.GetGenericOutgoingGraphView(source, destination, edge, ts)
                  .get_edges(post);
          if (out.begin() != out.end())
            return true;
        }
        if (destination == proof.post) {
          const auto in =
              graph.GetGenericIncomingGraphView(destination, source, edge, ts)
                  .get_edges(post);
          if (in.begin() != in.end())
            return true;
        }
      }
      return false;
    };
    for (const auto& change : changes) {
      if (change.kind == EdgeChangeKind::DELETE)
        continue;
      const auto& edge = change.identity;
      if (edge.edgeLabel == proof.container && edge.srcLabel == proof.forum &&
          edge.dstLabel == proof.post) {
        if (edge.src >= dateColumn->size() ||
            dates->get_prop(edge.src).type() == DataTypeId::kEmpty) {
          proof.noInteraction = false;
          return false;
        }
        const auto created = dateColumn->get_view(edge.src).milli_second;
        if (created < proof.from || created > proof.through)
          continue;
        proof.seedPosts.insert(edge.dst);
        if (incidentReply(edge.dst)) {
          proof.noInteraction = false;
          return false;
        }
      } else if (edge.edgeLabel == proof.reply &&
                 ((edge.srcLabel == proof.post &&
                   proof.seedPosts.contains(edge.src)) ||
                  (edge.dstLabel == proof.post &&
                   proof.seedPosts.contains(edge.dst)))) {
        proof.noInteraction = false;
        return false;
      }
    }
    return true;
  }
  struct ReplyTreeCount {
    struct Parent {
      label_t label = 0;
      vid_t vertex = kInvalidVid;
    };
    ReplyTreeCountProof proof;
    label_t comment, post, person, creator, reply;
    int commentContent, postContent, commentLength, postLength;
    int commentDate, postDate, postLanguage, countProperty = -1,
                                             presenceProperty = -1;
    bool ready = false;
    std::vector<Parent> parents;
    std::vector<vid_t> roots;
    std::vector<uint8_t> rootAllowed, commentEligible, postEligible;
    EdgeChangeBatch pending;
    template <class Set>
    void rememberAffected(PropertyGraph& graph, timestamp_t ts,
                          const EdgeChangeBatch& changes, Set& affected) const {
      const auto children =
          graph.GetGenericIncomingGraphView(comment, comment, reply, ts);
      const auto creators =
          graph.GetGenericOutgoingGraphView(comment, person, creator, ts);
      for (const auto& change : changes) {
        const auto& edge = change.identity;
        if (edge.edgeLabel == creator) {
          affected.insert(edge.dst);
          continue;
        }
        if (edge.edgeLabel != reply || edge.srcLabel != comment)
          continue;
        std::set<vid_t> seen{edge.src};
        std::vector<vid_t> queue{edge.src};
        for (size_t at = 0; at < queue.size(); ++at) {
          for (auto owner : creators.get_edges(queue[at]))
            affected.insert(owner);
          for (auto child : children.get_edges(queue[at]))
            if (seen.insert(child).second)
              queue.push_back(child);
        }
      }
    }
    bool allowedRoot(PropertyGraph& graph, vid_t root) const {
      if (root == kInvalidVid)
        return false;
      const auto language =
          graph.GetVertexPropertyColumn(post, postLanguage)->get_prop(root);
      if (language.type() != DataTypeId::kVarchar)
        return false;
      return std::any_of(
          languages().begin(), languages().end(), [&](const auto& item) {
            return std::string_view(item) == language.as_string_view();
          });
    }
    const std::vector<std::string>& languages() const {
      return proof.languages;
    }
    bool eligible(PropertyGraph& graph, label_t label, vid_t vertex) const {
      const bool isComment = label == comment;
      const auto content =
          graph
              .GetVertexPropertyColumn(label,
                                       isComment ? commentContent : postContent)
              ->get_prop(vertex);
      if (content.type() != DataTypeId::kVarchar ||
          (proof.nonempty_content && content.as_string_view().empty()))
        return false;
      const auto length = graph
                              .GetVertexPropertyColumn(
                                  label, isComment ? commentLength : postLength)
                              ->get_prop(vertex);
      if (length.type() != DataTypeId::kInt32 &&
          length.type() != DataTypeId::kInt64)
        return false;
      const auto size = length.type() == DataTypeId::kInt32 ? length.as_int32()
                                                            : length.as_int64();
      if (size >= proof.length_limit)
        return false;
      const auto date = graph
                            .GetVertexPropertyColumn(
                                label, isComment ? commentDate : postDate)
                            ->get_prop(vertex);
      return date.type() == DataTypeId::kTimestampMs &&
             date.as_datetime().milli_second > proof.created_after;
    }
  };
  std::optional<ReplyTreeCount> replyTreeCount;
  std::optional<GOptPlanner::SourceDependencies::FilteredNodeCount>
      filteredNodeCount;
  std::optional<GOptPlanner::SourceDependencies::FilteredTwoHopCount>
      filteredTwoHopCount;
  std::string filteredValueColumn;
  int64_t filteredBefore = 0;
  std::optional<int64_t> filteredAfter;
  bool filteredAfterInclusive = false;
  bool filteredDeltaReady = false;
  std::vector<int64_t> filteredDeltas;
  std::map<label_t, std::vector<uint8_t>> filteredTagMatches;
  std::map<label_t, std::vector<uint8_t>> filteredDateMatches;
  struct ActiveCreator {
    int64_t matchingTags = 0;
    std::map<vid_t, int64_t> creators;
  };
  struct CreatorCache {
    bool ready = false;
    std::map<vid_t, ActiveCreator> messages;
  };
  std::map<label_t, CreatorCache> filteredCreatorCache;
  struct CountStep {
    size_t relation, from, to;
  };
  std::vector<CountStep> countPath;
  std::optional<size_t> carrierCountNode;
  bool mirrorPending = false;
  const EdgeChange* mirrorBatch = nullptr;
  using MirrorUpdates =
      std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>;
  MirrorUpdates mirrorValueUpdates;
  MirrorUpdates mirrorPresenceUpdates;
  bool mirrorPublished = false;
  std::vector<CountStep> distinctPath;
  uint32_t distinctUpper = 0;
  bool forestRootTerminal = false;
  bool forestProofReady = false;
  size_t nonFunctionalParents = 0;
  std::map<label_t, std::vector<uint64_t>> parentCounts;
  size_t countCarrier = 0;
  size_t countDestination = 0;
  bool carrierAfterAggregate = false;
  double weightUnit = 1.0;
  phmap::flat_hash_map<uint32_t, int64_t> labelWeights;
  phmap::flat_hash_map<uint32_t, int64_t> secondaryLabelWeights;
  std::string secondaryColumn;
  phmap::flat_hash_map<uint64_t, int64_t> secondaryCountDeltas;
  int64_t secondaryContribution(const std::array<label_t, 4>& labels) const {
    uint32_t key = 0;
    for (size_t i = 0; i < nodeLabels.size(); ++i)
      key |= uint32_t(labels[i]) << (8 * i);
    return secondaryLabelWeights.at(key);
  }
  int64_t contribution(const std::array<label_t, 4>& labels) const {
    if (labelWeights.empty())
      return 1;
    uint32_t key = 0;
    for (size_t i = 0; i < nodeLabels.size(); ++i)
      key |= uint32_t(labels[i]) << (8 * i);
    return labelWeights.at(key);
  }
  int64_t maxUnits() const {
    return labelWeights.empty() ? std::numeric_limits<int64_t>::max()
                                : int64_t{1} << 53;
  }
  Property pathValue(__int128 units, int64_t multiplicity,
                     bool rowCount) const {
    if (units < 0 || units > maxUnits())
      THROW_RUNTIME_ERROR("Carrier path aggregate is out of range");
    if (carrierAfterAggregate && units && multiplicity > 1)
      THROW_RUNTIME_ERROR("REL FILL requires one source row per endpoint key");
    if (rowCount)
      return Property::from_int64(
          units ? (carrierAfterAggregate ? multiplicity : 1) : 0);
    if (!carrierAfterAggregate)
      units *= multiplicity;
    if (units > maxUnits())
      THROW_RUNTIME_ERROR("Carrier path aggregate is out of range");
    return labelWeights.empty()
               ? Property::from_int64(int64_t(units))
               : Property::from_double(double(units) * weightUnit);
  }
  int64_t storedUnits(const Property& value) const {
    if (labelWeights.empty())
      return value.as_int64();
    const double units = value.as_double() / weightUnit;
    if (!std::isfinite(units) || units < 0 || units > double(maxUnits()) ||
        units != std::floor(units))
      THROW_RUNTIME_ERROR(
          "Carrier SUM is outside the exact fixed-point domain");
    return int64_t(units);
  }
  bool countDeltaReady = false;
  phmap::flat_hash_map<uint64_t, int64_t> countDeltas;
  bool carrierPairsReady = false;
  struct CarrierPair {
    int32_t first = -1;
    std::vector<int32_t> parallel;
  };
  // Endpoint pairs have stable dense slots. Store their mutable state once,
  // so a batch can resolve keys in parallel and then update disjoint slots
  // without mutating a shared hash table.
  std::vector<CarrierPair> carrierPairs;
  phmap::flat_hash_map<uint64_t, size_t> carrierPairKeys;
  std::vector<uint64_t> carrierKeyOrder;
  std::vector<uint8_t> carrierActive;
  bool carrierPairsOnly = false;
  std::vector<size_t> changedCarrierSlots;
  bool independentPathCache = false;
  bool pathCountsReady = false;
  phmap::flat_hash_map<uint64_t, int64_t> pathCounts;
  phmap::flat_hash_set<vid_t> parallelCarrierSources;
  void prepareCarrierPairs(PropertyGraph& graph, timestamp_t ts) {
    if (carrierPairsReady)
      return;
    const auto [src, dst] = pairs.front();
    carrierPairs.clear();
    carrierPairKeys.clear();
    carrierKeyOrder.clear();
    carrierActive.clear();
    parallelCarrierSources.clear();
    const auto capacity = std::min<size_t>(graph.EdgeNum(src, target, dst),
                                           graph.LidNum(src) * 32);
    carrierPairs.reserve(capacity);
    carrierPairKeys.reserve(capacity);
    const auto view = graph.GetGenericOutgoingGraphView(src, dst, target, ts);
    graph.GetVertexSet(src, ts).foreach_vertex([&](vid_t source) {
      const auto adjacent = view.get_edges(source);
      for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
        const auto key = (uint64_t(source) << 32) | edge.get_vertex();
        auto [entry, inserted] =
            carrierPairKeys.try_emplace(key, carrierPairs.size());
        if (inserted) {
          carrierPairs.emplace_back();
          carrierKeyOrder.push_back(key);
          carrierActive.push_back(1);
          carrierPairs.back().first = edge.get_offset();
        } else {
          carrierPairs[entry->second].parallel.push_back(edge.get_offset());
          parallelCarrierSources.insert(source);
        }
      }
    });
    carrierPairsReady = true;
  }
  bool updateKnownCarrierPairs(const EdgeChangeBatch& changes, bool mutate,
                               bool insert, size_t workers_count,
                               std::vector<uint8_t>& touched_sources) {
    const size_t domain = touched_sources.size();
    if (!domain || workers_count < 2 ||
        neug::fill::env(neug::fill::Flag::DisableCarrierBatchParallel))
      return false;
    struct Group {
      size_t slot, begin, end;
    };
    struct Partition {
      std::vector<const PhysicalEdgeIdentity*> events;
      std::vector<Group> groups;
      std::vector<vid_t> parallel_sources;
    };
    std::vector<Partition> partitions(workers_count);
    for (auto& part : partitions)
      part.events.reserve(changes.size() / workers_count + 1);
    for (const auto& change : changes) {
      const auto& edge = change.identity;
      if (edge.src >= domain)
        THROW_RUNTIME_ERROR("Carrier batch source is out of range");
      partitions[size_t(edge.src) * workers_count / domain].events.push_back(
          &edge);
    }
    std::atomic<bool> known{true};
    std::vector<std::exception_ptr> errors(workers_count);
    auto parallel = [&](const auto& action) {
      auto checked = [&](size_t worker) {
        try {
          action(worker);
        } catch (...) { errors[worker] = std::current_exception(); }
      };
      std::vector<std::jthread> workers;
      for (size_t worker = 1; worker < workers_count; ++worker)
        workers.emplace_back(checked, worker);
      checked(0);
      for (auto& worker : workers)
        worker.join();
      for (const auto& error : errors)
        if (error)
          std::rethrow_exception(error);
    };
    const auto& lookup = carrierPairKeys;
    parallel([&](size_t worker) {
      auto& part = partitions[worker];
      std::sort(part.events.begin(), part.events.end(),
                [](const auto* a, const auto* b) {
                  return std::tie(a->src, a->dst, a->oeOffset) <
                         std::tie(b->src, b->dst, b->oeOffset);
                });
      part.groups.reserve(part.events.size());
      for (size_t begin = 0; begin < part.events.size();) {
        const auto& first = *part.events[begin];
        size_t end = begin + 1;
        while (end < part.events.size() && part.events[end]->src == first.src &&
               part.events[end]->dst == first.dst)
          ++end;
        const auto found = lookup.find((uint64_t(first.src) << 32) | first.dst);
        if (found == lookup.end()) {
          known.store(false);
          return;
        }
        part.groups.push_back({found->second, begin, end});
        begin = end;
      }
    });
    // New endpoint pairs take the serial registration path. No cache state
    // has changed yet, and all readers have joined before any reallocation.
    if (!known.load())
      return false;
    parallel([&](size_t worker) {
      auto& part = partitions[worker];
      for (const auto& group : part.groups) {
        auto& pair = carrierPairs[group.slot];
        const auto source = part.events[group.begin]->src;
        touched_sources[source] = 1;
        if (!mutate)
          continue;
        for (size_t i = group.begin; i < group.end; ++i) {
          const auto offset = part.events[i]->oeOffset;
          if (insert) {
            if (pair.first < 0)
              pair.first = offset;
            else
              pair.parallel.push_back(offset);
          } else if (pair.first == offset) {
            pair.first = pair.parallel.empty() ? -1 : pair.parallel.back();
            if (!pair.parallel.empty())
              pair.parallel.pop_back();
          } else {
            const auto found =
                std::find(pair.parallel.begin(), pair.parallel.end(), offset);
            if (found == pair.parallel.end())
              THROW_RUNTIME_ERROR("Carrier cache lost a deleted physical edge");
            pair.parallel.erase(found);
          }
        }
        carrierActive[group.slot] = pair.first >= 0;
        if (!pair.parallel.empty() && (part.parallel_sources.empty() ||
                                       part.parallel_sources.back() != source))
          part.parallel_sources.push_back(source);
      }
    });
    size_t added = 0;
    for (const auto& part : partitions)
      added += part.groups.size();
    changedCarrierSlots.reserve(changedCarrierSlots.size() + added);
    for (const auto& part : partitions) {
      for (const auto& group : part.groups)
        changedCarrierSlots.push_back(group.slot);
      for (auto source : part.parallel_sources)
        parallelCarrierSources.insert(source);
    }
    return true;
  }
  struct ForestPlan {
    bool outgoing;
    uint32_t lower, upper;
    std::vector<EdgeTableSubscription> hops;
    bool unbounded = false;
  };
  std::map<std::pair<label_t, label_t>, ForestPlan> forestPlans;
  std::unique_ptr<execution::Pipeline> pipeline;
  std::unique_ptr<execution::Pipeline> keyedPipeline;
  std::optional<physical::PhysicalPlan> partitionedNodePlan;
  std::vector<std::unique_ptr<execution::Pipeline>> keyedWorkers;
  std::map<std::pair<label_t, label_t>, physical::PhysicalPlan>
      partitionedPairPlans;
  std::map<std::pair<label_t, label_t>,
           std::vector<std::unique_ptr<execution::Pipeline>>>
      keyedPairWorkers;
  std::map<std::pair<label_t, label_t>, std::unique_ptr<execution::Pipeline>>
      keyedPairPipelines;
  std::map<std::pair<label_t, label_t>, std::unique_ptr<execution::Pipeline>>
      keyedPairProofs;
  std::vector<std::set<label_t>> nodeLabels;
  std::vector<std::vector<EdgeTableSubscription>> hopTables;
  std::vector<int> parentRel;
  std::vector<size_t> edgeCarrierOrder;
  std::vector<size_t> edgeCarrierDepth;
  bool recursiveCarrierTree = false;
  bool directCarrierEdges = false;
  size_t anchor = 0;
  bool full = true;
  const char* fullReason = "initialization";
  void requireFull(const char* reason) {
    if (!full)
      fullReason = reason;
    full = true;
  }
  // Ordered compact blocks retain deterministic key order without allocating
  // a separate tree node for every affected carrier in a large batch.
  std::map<label_t, phmap::btree_set<vid_t>> affected;
  std::set<std::pair<label_t, vid_t>> unsafeKeys;
  std::map<std::pair<label_t, label_t>, std::unique_ptr<execution::Pipeline>>
      pairPipelines;
  std::map<std::pair<label_t, label_t>, std::unique_ptr<execution::Pipeline>>
      pairProofs;
  std::shared_ptr<std::atomic<bool>> rewriteState;
  std::shared_ptr<std::atomic<bool>> endpointSetState;
  bool dirty = false;
  bool initialized = false;
  // Exact, collision-free bytes captured at construction, before a later DDL
  // can mutate the schema objects. Empty means identity completeness was not
  // established and initialization must not be reused.
  std::optional<std::string> initializationIdentity;
  bool node;
  bool derived;
  label_t target;
  std::vector<std::pair<label_t, label_t>> pairs;
  std::vector<std::string> columns;
  std::string source;
  std::unordered_set<std::string> readProperties;
  bool references(const std::string& name) const {
    auto key = name;
    std::transform(key.begin(), key.end(), key.begin(),
                   [](unsigned char c) { return std::toupper(c); });
    return readProperties.count(key) != 0;
  }
  std::vector<std::pair<label_t, int>> vertexProperties;
  struct Hop {
    label_t from, to, edge;
    bool outgoing;
    GenericView view;
  };
  std::vector<Hop> pathHops(const CountStep& step, bool reverse,
                            PropertyGraph& graph, timestamp_t ts,
                            const common::PatternIR& pattern) const {
    const auto& rel = pattern.relsInfo[step.relation];
    const auto start = reverse ? step.to : step.from;
    const auto end = reverse ? step.from : step.to;
    const bool out = (start == rel.srcNodeIdx) ==
                     (rel.edgeType == common::EdgeType::OUTGOING);
    std::vector<Hop> result;
    for (const auto& table : hopTables[step.relation])
      for (bool direction : {true, false}) {
        if (rel.edgeType != common::EdgeType::UNDIRECTED && direction != out)
          continue;
        const auto from = direction ? table.src_label : table.dst_label;
        const auto to = direction ? table.dst_label : table.src_label;
        if (rel.relType == common::QueryRelType::NON_RECURSIVE &&
            (!nodeLabels[start].contains(from) ||
             !nodeLabels[end].contains(to)))
          continue;
        result.push_back({from, to, table.edge_label, direction,
                          direction ? graph.GetGenericOutgoingGraphView(
                                          from, to, table.edge_label, ts)
                                    : graph.GetGenericIncomingGraphView(
                                          from, to, table.edge_label, ts)});
      }
    return result;
  }
  void preparePathCounts(PropertyGraph& graph, timestamp_t ts,
                         const common::PatternIR& pattern) {
    if (!independentPathCache || pathCountsReady)
      return;
    pathCounts.clear();
    const auto first = pathHops(countPath[0], false, graph, ts, pattern);
    const auto second = pathHops(countPath[1], false, graph, ts, pattern);
    const auto [src, dst] = pairs.front();
    graph.GetVertexSet(src, ts).foreach_vertex([&](vid_t source) {
      for (const auto& a : first)
        if (a.from == src)
          for (auto middle : a.view.get_edges(source))
            for (const auto& b : second)
              if (a.to == b.from && b.to == dst)
                for (auto destination : b.view.get_edges(middle)) {
                  auto& count =
                      pathCounts[(uint64_t(source) << 32) | destination];
                  if (count == std::numeric_limits<int64_t>::max())
                    THROW_RUNTIME_ERROR("Path COUNT cache overflow");
                  ++count;
                }
    });
    pathCountsReady = true;
  }
  bool queueFilteredCount(PropertyGraph& graph, timestamp_t ts,
                          const EdgeChangeBatch& changes,
                          const common::PatternIR& pattern, size_t maxWorkers) {
    if (!filteredNodeCount || !initialized || full || changes.empty() ||
        (dirty && !filteredDeltaReady) ||
        neug::fill::env(neug::fill::Flag::DisableFilteredNodeCount))
      return false;
    const auto& table = changes.front().identity;
    if (std::none_of(hopTables[0].begin(), hopTables[0].end(),
                     [&](const auto& t) {
                       return t.edge_label == table.edgeLabel &&
                              t.src_label == table.srcLabel &&
                              t.dst_label == table.dstLabel;
                     }))
      return false;
    const auto& rel = pattern.relsInfo.front();
    const auto physicalSource = rel.edgeType == common::EdgeType::INCOMING
                                    ? rel.dstNodeIdx
                                    : rel.srcNodeIdx;
    const bool countedSource = physicalSource == filteredNodeCount->node;
    const auto countedLabel = countedSource ? table.srcLabel : table.dstLabel;
    const auto anchorLabel = countedSource ? table.dstLabel : table.srcLabel;
    if (anchorLabel != target ||
        !nodeLabels[filteredNodeCount->node].contains(countedLabel))
      return false;
    const auto property = graph.schema()
                              .get_vertex_schema(countedLabel)
                              ->get_property_index(filteredNodeCount->property);
    auto column = graph.GetVertexPropertyColumn(countedLabel, property);
    auto* timestamps = dynamic_cast<DateTimeColumn*>(column.get());
    if (!timestamps)
      return false;
    const size_t domain = graph.LidNum(target);
    if (domain > (size_t{1} << 20))
      return false;
    const auto kind = changes.front().kind;
    const int64_t sign = kind == EdgeChangeKind::INSERT ? 1 : -1;
    const size_t workerLimit = changes.size() >= (size_t{1} << 19) ? 12 : 8;
    const size_t memoryLimit =
        domain ? std::max<size_t>(
                     1, (size_t{64} << 20) / (domain * sizeof(int64_t)))
               : 1;
    const size_t workers = std::max<size_t>(
        1, std::min<size_t>({maxWorkers, workerLimit, memoryLimit,
                             (changes.size() + 32767) / 32768}));
    std::vector<std::vector<int64_t>> counts(workers);
    std::vector<std::exception_ptr> errors(workers);
    auto work = [&](size_t worker) {
      try {
        counts[worker].assign(domain, 0);
        for (size_t i = changes.size() * worker / workers;
             i < changes.size() * (worker + 1) / workers; ++i) {
          if (i + 32 < changes.size() * (worker + 1) / workers) {
            const auto& later = changes[i + 32].identity;
            const auto vertex = countedSource ? later.src : later.dst;
            if (vertex < timestamps->size())
              __builtin_prefetch(timestamps->buffer().data() + vertex, 0, 1);
          }
          const auto& event = changes[i];
          const auto& edge = event.identity;
          if (event.kind != kind || !edge.valid() ||
              edge.srcLabel != table.srcLabel ||
              edge.dstLabel != table.dstLabel ||
              edge.edgeLabel != table.edgeLabel)
            THROW_RUNTIME_ERROR("Invalid filtered COUNT event batch");
          const auto counted = countedSource ? edge.src : edge.dst;
          const auto key = countedSource ? edge.dst : edge.src;
          if (counted >= timestamps->size())
            THROW_RUNTIME_ERROR("Filtered COUNT vertex out of range");
          const auto timestamp = timestamps->get_view(counted).milli_second;
          if (timestamp < filteredBefore &&
              (!filteredAfter ||
               (filteredAfterInclusive ? timestamp >= *filteredAfter
                                       : timestamp > *filteredAfter))) {
            auto& count = counts[worker].at(key);
            if (__builtin_add_overflow(count, sign, &count))
              THROW_RUNTIME_ERROR("Filtered COUNT overflow");
          }
        }
      } catch (...) { errors[worker] = std::current_exception(); }
    };
    RunCountWorkers(workers, work);
    for (const auto& error : errors)
      if (error)
        std::rethrow_exception(error);
    if (!filteredDeltaReady)
      filteredDeltas.assign(domain, 0);
    else
      filteredDeltas.resize(domain, 0);
    for (size_t key = 0; key < domain; ++key) {
      int64_t value = 0;
      for (const auto& partial : counts)
        if (__builtin_add_overflow(value, partial[key], &value))
          THROW_RUNTIME_ERROR("Filtered COUNT merge overflow");
      if (!value)
        continue;
      if (__builtin_add_overflow(filteredDeltas[key], value,
                                 &filteredDeltas[key]))
        THROW_RUNTIME_ERROR("Filtered COUNT pending delta overflow");
      affected[target].emplace_hint(affected[target].end(),
                                    static_cast<vid_t>(key));
    }
    dirty = true;
    filteredDeltaReady = true;
    return true;
  }
  bool queueFilteredTwoHopCount(PropertyGraph& graph, timestamp_t ts,
                                const EdgeChangeBatch& changes,
                                const common::PatternIR& pattern,
                                size_t maxWorkers) {
    const bool profile =
        neug::fill::env(neug::fill::Flag::FillMaintenanceProfile) != nullptr;
    if (profile)
      LOG(INFO) << "FilteredTwoHopQueue guard proof="
                << bool(filteredTwoHopCount) << " initialized=" << initialized
                << " full=" << full << " changes=" << changes.size()
                << " dirty=" << dirty << " delta_ready=" << filteredDeltaReady
                << " disabled="
                << bool(neug::fill::env(
                       neug::fill::Flag::DisableFilteredTwoHopCount));
    if (!filteredTwoHopCount || !initialized || full || changes.empty() ||
        (dirty && !filteredDeltaReady) ||
        neug::fill::env(neug::fill::Flag::DisableFilteredTwoHopCount))
      return false;
    const auto& proof = *filteredTwoHopCount;
    const auto& table = changes.front().identity;
    const auto matchesTable = [&](size_t relation) {
      return std::any_of(hopTables[relation].begin(), hopTables[relation].end(),
                         [&](const auto& candidate) {
                           return candidate.edge_label == table.edgeLabel &&
                                  candidate.src_label == table.srcLabel &&
                                  candidate.dst_label == table.dstLabel;
                         });
    };
    const bool creatorChange =
        matchesTable(proof.creatorRel) &&
        nodeLabels[proof.messageNode].contains(table.srcLabel) &&
        table.dstLabel == target;
    const bool tagChange =
        matchesTable(proof.tagRel) &&
        nodeLabels[proof.messageNode].contains(table.srcLabel) &&
        nodeLabels[proof.tagNode].contains(table.dstLabel);
    if (profile)
      LOG(INFO) << "FilteredTwoHopQueue table edge="
                << unsigned(table.edgeLabel)
                << " src=" << unsigned(table.srcLabel)
                << " dst=" << unsigned(table.dstLabel)
                << " creator_table=" << matchesTable(proof.creatorRel)
                << " tag_table=" << matchesTable(proof.tagRel)
                << " message_src="
                << nodeLabels[proof.messageNode].contains(table.srcLabel)
                << " target_dst=" << (table.dstLabel == target) << " tag_dst="
                << nodeLabels[proof.tagNode].contains(table.dstLabel)
                << " creator_change=" << creatorChange
                << " tag_change=" << tagChange;
    if (creatorChange == tagChange)
      return false;
    const auto kind = changes.front().kind;
    const int64_t sign = kind == EdgeChangeKind::INSERT ? 1 : -1;
    const size_t domain = graph.LidNum(target);
    if (profile)
      LOG(INFO) << "FilteredTwoHopQueue domain=" << domain;
    if (domain > (size_t{1} << 20))
      return false;
    const auto validate = [&](const EdgeChange& event) {
      const auto& edge = event.identity;
      if (event.kind != kind || !edge.valid() ||
          edge.edgeLabel != table.edgeLabel ||
          edge.srcLabel != table.srcLabel || edge.dstLabel != table.dstLabel)
        THROW_RUNTIME_ERROR("Invalid filtered two-hop COUNT event batch");
    };
    bool bitmapRebuilt = false;
    for (auto label : nodeLabels[proof.tagNode]) {
      auto& bitmap = filteredTagMatches[label];
      if (bitmap.size() == graph.LidNum(label))
        continue;
      bitmapRebuilt = true;
      bitmap.assign(graph.LidNum(label), 0);
      const auto property =
          graph.schema().get_vertex_schema(label)->get_property_index(
              proof.tagProperty);
      const auto column = graph.GetVertexPropertyColumn(label, property);
      graph.GetVertexSet(label, ts).foreach_vertex([&](vid_t vertex) {
        const auto value = column->get_prop(vertex);
        bitmap[vertex] = value.type() == DataTypeId::kVarchar &&
                         value.as_string_view() == proof.tagValue;
      });
    }
    for (auto label : nodeLabels[proof.messageNode]) {
      auto& bitmap = filteredDateMatches[label];
      if (bitmap.size() == graph.LidNum(label))
        continue;
      bitmapRebuilt = true;
      bitmap.assign(graph.LidNum(label), 0);
      const auto property =
          graph.schema().get_vertex_schema(label)->get_property_index(
              proof.timestampProperty);
      const auto column = graph.GetVertexPropertyColumn(label, property);
      const auto* dates = dynamic_cast<DateTimeColumn*>(column.get());
      if (!dates)
        THROW_RUNTIME_ERROR(
            "Filtered two-hop COUNT timestamp column changed type");
      graph.GetVertexSet(label, ts).foreach_vertex([&](vid_t vertex) {
        const auto value = dates->get_view(vertex).milli_second;
        bitmap[vertex] = value < filteredBefore &&
                         (!filteredAfter ||
                          (filteredAfterInclusive ? value >= *filteredAfter
                                                  : value > *filteredAfter));
      });
    }
    const auto creatorHops =
        pathHops(CountStep{proof.creatorRel, proof.messageNode, anchor}, false,
                 graph, ts, pattern);
    const auto tagHops =
        pathHops(CountStep{proof.tagRel, proof.messageNode, proof.tagNode},
                 false, graph, ts, pattern);
    const auto& dates = filteredDateMatches.at(table.srcLabel);
    const auto tagCount = [&](label_t label, vid_t message) {
      int64_t count = 0;
      for (const auto& hop : tagHops)
        if (hop.from == label) {
          const auto& bitmap = filteredTagMatches.at(hop.to);
          for (auto edge : hop.view.get_edges(message)) {
            if (edge >= bitmap.size())
              THROW_RUNTIME_ERROR("Filtered two-hop TAG out of range");
            count += bitmap[edge];
          }
        }
      return count;
    };
    const auto creatorCount = [&](label_t label, vid_t message, vid_t person) {
      int64_t count = 0;
      for (const auto& hop : creatorHops)
        if (hop.from == label)
          for (auto edge : hop.view.get_edges(message))
            count += edge == person;
      return count;
    };
    if (tagChange || bitmapRebuilt)
      filteredCreatorCache.clear();
    auto& creatorCache = filteredCreatorCache[table.srcLabel];
    if (creatorChange && kind == EdgeChangeKind::DELETE &&
        !creatorCache.ready) {
      // Build the small set of dated messages carrying a matching tag from
      // the reverse physical HASTAG view. DELETE callbacks see the prestate.
      const auto reverseTags =
          pathHops(CountStep{proof.tagRel, proof.tagNode, proof.messageNode},
                   false, graph, ts, pattern);
      creatorCache.messages.clear();
      for (const auto& [label, bitmap] : filteredTagMatches)
        for (vid_t tag = 0; tag < bitmap.size(); ++tag) {
          if (!bitmap[tag])
            continue;
          for (const auto& hop : reverseTags)
            if (hop.from == label && hop.to == table.srcLabel)
              for (auto message : hop.view.get_edges(tag)) {
                if (message >= dates.size())
                  THROW_RUNTIME_ERROR(
                      "Filtered two-hop reverse TAG out of range");
                if (!dates[message])
                  continue;
                auto& entry = creatorCache.messages[message];
                if (entry.matchingTags == std::numeric_limits<int64_t>::max())
                  THROW_RUNTIME_ERROR("Filtered two-hop matching TAG overflow");
                ++entry.matchingTags;
              }
        }
      if (creatorCache.messages.size() <= 65536) {
        for (auto& [message, entry] : creatorCache.messages)
          for (const auto& hop : creatorHops)
            if (hop.from == table.srcLabel)
              for (auto person : hop.view.get_edges(message)) {
                auto& count = entry.creators[person];
                if (count == std::numeric_limits<int64_t>::max())
                  THROW_RUNTIME_ERROR(
                      "Filtered two-hop creator cache overflow");
                ++count;
              }
        creatorCache.ready = true;
      } else
        creatorCache.messages.clear();
    }
    std::map<vid_t, int64_t> deltas;
    const auto add = [&](vid_t person, int64_t delta) {
      if (person >= domain)
        THROW_RUNTIME_ERROR("Filtered two-hop PERSON out of range");
      if (!delta)
        return;
      auto& value = deltas[person];
      if (__builtin_add_overflow(value, delta, &value))
        THROW_RUNTIME_ERROR("Filtered two-hop COUNT delta overflow");
    };
    const auto publishDeltas = [&] {
      if (!filteredDeltaReady)
        filteredDeltas.assign(domain, 0);
      else
        filteredDeltas.resize(domain, 0);
      for (const auto& [person, delta] : deltas) {
        if (!delta)
          continue;
        auto& pending = filteredDeltas[person];
        if (__builtin_add_overflow(pending, delta, &pending))
          THROW_RUNTIME_ERROR("Filtered two-hop pending delta overflow");
        affected[target].insert(person);
      }
      dirty = true;
      filteredDeltaReady = true;
      return true;
    };
    const size_t workers = std::max<size_t>(
        1, std::min<size_t>({maxWorkers, 4, (changes.size() + 32767) / 32768}));
    if (creatorChange && kind == EdgeChangeKind::INSERT && creatorCache.ready) {
      // Compare the complete creator multiset of each relevant message with
      // the post-DELETE snapshot. INSERT can only increase these counts, so
      // an unchanged snapshot proves that every event has zero contribution.
      std::vector<std::exception_ptr> validationErrors(workers);
      RunCountWorkers(workers, [&](size_t worker) {
        try {
          for (size_t i = changes.size() * worker / workers;
               i < changes.size() * (worker + 1) / workers; ++i) {
            const auto& event = changes[i];
            validate(event);
            if (event.identity.src >= dates.size() ||
                event.identity.dst >= domain)
              THROW_RUNTIME_ERROR(
                  "Filtered two-hop creator event out of range");
          }
        } catch (...) { validationErrors[worker] = std::current_exception(); }
      });
      for (const auto& error : validationErrors)
        if (error)
          std::rethrow_exception(error);
      std::map<vid_t, std::map<vid_t, int64_t>> next;
      std::map<vid_t, int64_t> fastDeltas;
      bool validSnapshot = true;
      for (const auto& [message, entry] : creatorCache.messages) {
        auto& current = next[message];
        for (const auto& hop : creatorHops)
          if (hop.from == table.srcLabel)
            for (auto person : hop.view.get_edges(message)) {
              auto& count = current[person];
              if (count == std::numeric_limits<int64_t>::max())
                THROW_RUNTIME_ERROR("Filtered two-hop creator cache overflow");
              ++count;
            }
        for (const auto& [person, previous] : entry.creators)
          if (current[person] < previous)
            validSnapshot = false;
        if (!validSnapshot)
          break;
        for (const auto& [person, count] : current) {
          const auto previous = entry.creators.contains(person)
                                    ? entry.creators.at(person)
                                    : int64_t{0};
          if (proof.distinct) {
            // One message contributes at most once to each creator, even
            // when multiple TAG or HASCREATOR edges have the same endpoints.
            if (previous == 0 && count > 0) {
              auto& total = fastDeltas[person];
              if (__builtin_add_overflow(total, int64_t{1}, &total))
                THROW_RUNTIME_ERROR("Filtered two-hop DISTINCT delta overflow");
            }
            continue;
          }
          const __int128 amount =
              __int128(count - previous) * entry.matchingTags;
          if (amount > std::numeric_limits<int64_t>::max())
            THROW_RUNTIME_ERROR("Filtered two-hop creator delta overflow");
          auto& total = fastDeltas[person];
          if (__builtin_add_overflow(total, int64_t(amount), &total))
            THROW_RUNTIME_ERROR("Filtered two-hop creator delta overflow");
        }
      }
      if (validSnapshot) {
        for (const auto& [person, delta] : fastDeltas)
          add(person, delta);
        for (auto& [message, entry] : creatorCache.messages)
          entry.creators = std::move(next.at(message));
        return publishDeltas();
      }
      creatorCache.ready = false;
      creatorCache.messages.clear();
    }
    struct Partial {
      std::map<vid_t, int64_t> personDeltas;
      std::map<std::tuple<label_t, vid_t, vid_t>, int64_t> creatorGroups;
      std::map<std::pair<label_t, vid_t>, int64_t> tagGroups;
      std::map<std::pair<vid_t, vid_t>, int64_t> creatorRemoved;
    };
    std::vector<Partial> partials(workers);
    std::vector<std::exception_ptr> errors(workers);
    const auto& tags =
        tagChange ? filteredTagMatches.at(table.dstLabel) : dates;
    const auto work = [&](size_t worker) {
      try {
        auto& partial = partials[worker];
        const size_t begin = changes.size() * worker / workers;
        const size_t end = changes.size() * (worker + 1) / workers;
        for (size_t i = begin; i < end; ++i) {
          const auto& event = changes[i];
          validate(event);
          const auto& edge = event.identity;
          if (edge.src >= dates.size())
            THROW_RUNTIME_ERROR("Filtered two-hop message out of range");
          if (creatorChange) {
            if (!dates[edge.src])
              continue;
            if (kind == EdgeChangeKind::DELETE && creatorCache.ready &&
                creatorCache.messages.contains(edge.src)) {
              auto& removed = partial.creatorRemoved[{edge.src, edge.dst}];
              if (removed == std::numeric_limits<int64_t>::max())
                THROW_RUNTIME_ERROR(
                    "Filtered two-hop creator deletion overflow");
              ++removed;
            }
            if (!proof.distinct) {
              if (edge.dst >= domain)
                THROW_RUNTIME_ERROR("Filtered two-hop PERSON out of range");
              const auto delta = sign * tagCount(edge.srcLabel, edge.src);
              if (!delta)
                continue;
              auto& value = partial.personDeltas[edge.dst];
              if (__builtin_add_overflow(value, delta, &value))
                THROW_RUNTIME_ERROR("Filtered two-hop COUNT delta overflow");
            } else if (tagCount(edge.srcLabel, edge.src)) {
              auto& amount =
                  partial.creatorGroups[{edge.srcLabel, edge.src, edge.dst}];
              if (amount == std::numeric_limits<int64_t>::max())
                THROW_RUNTIME_ERROR("Filtered two-hop creator batch overflow");
              ++amount;
            }
          } else {
            if (edge.dst >= tags.size())
              THROW_RUNTIME_ERROR("Filtered two-hop TAG out of range");
            // The tag bitmap is usually tiny and highly selective. Probe it
            // before the much larger message-date bitmap, while retaining
            // the same bounds and event validation above.
            if (!tags[edge.dst] || !dates[edge.src])
              continue;
            auto& amount = partial.tagGroups[{edge.srcLabel, edge.src}];
            if (amount == std::numeric_limits<int64_t>::max())
              THROW_RUNTIME_ERROR("Filtered two-hop tag batch overflow");
            ++amount;
          }
        }
      } catch (...) { errors[worker] = std::current_exception(); }
    };
    RunCountWorkers(workers, work);
    for (const auto& error : errors)
      if (error)
        std::rethrow_exception(error);
    if (creatorChange && kind == EdgeChangeKind::DELETE && creatorCache.ready)
      for (const auto& partial : partials)
        for (const auto& [key, removed] : partial.creatorRemoved) {
          const auto [message, person] = key;
          auto& creators = creatorCache.messages.at(message).creators;
          auto& count = creators.at(person);
          if (count < removed)
            THROW_RUNTIME_ERROR("Filtered two-hop creator deletion mismatch");
          count -= removed;
          if (!count)
            creators.erase(person);
        }
    if (creatorChange) {
      if (!proof.distinct) {
        for (const auto& partial : partials)
          for (const auto& [person, delta] : partial.personDeltas)
            add(person, delta);
      } else {
        std::map<std::tuple<label_t, vid_t, vid_t>, int64_t> selected;
        for (const auto& partial : partials)
          for (const auto& [key, amount] : partial.creatorGroups) {
            auto& total = selected[key];
            if (__builtin_add_overflow(total, amount, &total))
              THROW_RUNTIME_ERROR("Filtered two-hop creator batch overflow");
          }
        for (const auto& [key, amount] : selected) {
          const auto [label, message, person] = key;
          const auto current = creatorCount(label, message, person);
          if (current < amount)
            THROW_RUNTIME_ERROR(
                "Filtered two-hop creator multiplicity mismatch");
          if (current > 0 && current - amount == 0)
            add(person, sign);
        }
      }
    } else {
      std::map<std::pair<label_t, vid_t>, int64_t> selected;
      for (const auto& partial : partials)
        for (const auto& [key, amount] : partial.tagGroups) {
          auto& total = selected[key];
          if (__builtin_add_overflow(total, amount, &total))
            THROW_RUNTIME_ERROR("Filtered two-hop tag batch overflow");
        }
      for (const auto& [key, amount] : selected) {
        const auto [label, message] = key;
        if (proof.distinct) {
          const auto current = tagCount(label, message);
          if (current < amount)
            THROW_RUNTIME_ERROR("Filtered two-hop tag multiplicity mismatch");
          if (current - amount > 0)
            continue;
        }
        std::set<vid_t> seen;
        for (const auto& hop : creatorHops)
          if (hop.from == label)
            for (auto person : hop.view.get_edges(message))
              if (!proof.distinct || seen.insert(person).second)
                add(person, sign * (proof.distinct ? 1 : amount));
      }
    }
    return publishDeltas();
  }
};

namespace fill_detail {

bool FillMaintenanceProfileEnabled();

struct FillMaintenanceProfile {
  std::atomic<int64_t> match_ns{0};
  std::atomic<int64_t> merge_ns{0};
  std::atomic<int64_t> count_ns{0};
  std::atomic<int64_t> writeback_ns{0};
  std::atomic<uint64_t> batches{0};
  std::atomic<uint64_t> pipeline_rows{0};
  std::atomic<uint64_t> writeback_writes{0};
};

extern FillMaintenanceProfile g_fill_maintenance_profile;

std::optional<PhysicalEdgeIdentity> ResolvePhysicalEdgeIdentity(
    PropertyGraph& graph, timestamp_t ts, const execution::EdgeRecord& edge);

std::optional<PhysicalEdgeIdentity> ResolvePhysicalEdgeIdentity(
    StorageReadInterface& graph, const execution::EdgeRecord& edge);

// Runtime-only pipeline stage for repeated occurrences of one event label.
// It sees the complete MATCH binding, retains only the canonical
// (eventId, relationship-position) owner, removes duplicate bindings, and
// reshuffles the Context before the contribution Project + GroupBy executes.
// Keeping this as an IOperator is important: filtered rows never cross the
// pipeline boundary into the maintenance host code.
class AnchoredOwnershipFilterOpr final : public execution::IOperator {
 public:
  AnchoredOwnershipFilterOpr(
      std::string targetName, size_t eventRelPos,
      std::vector<int32_t> nodeAliases, std::vector<int32_t> relAliases,
      std::shared_ptr<AnchoredOwnershipFilterState> state)
      : targetName_(std::move(targetName)),
        eventRelPos_(eventRelPos),
        nodeAliases_(std::move(nodeAliases)),
        relAliases_(std::move(relAliases)),
        state_(std::move(state)) {}

  std::string get_operator_name() const override {
    return "AnchoredOwnershipFilterOpr";
  }

  neug::result<execution::Context> Eval(IStorageInterface& graphInterface,
                                        const execution::ParamsMap& params,
                                        execution::Context&& ctx,
                                        execution::OprTimer* timer) override {
    (void) params;
    (void) timer;
    auto* reader = dynamic_cast<StorageReadInterface*>(&graphInterface);
    if (reader == nullptr || state_ == nullptr ||
        state_->changedEdges == nullptr) {
      THROW_RUNTIME_ERROR("Anchored ownership filter has no batch state for " +
                          targetName_);
    }
    if (eventRelPos_ >= relAliases_.size()) {
      THROW_RUNTIME_ERROR(
          "Anchored ownership filter has an invalid event position for " +
          targetName_);
    }

    const size_t rowCount = ctx.row_num();
    std::vector<std::shared_ptr<execution::IVertexColumn>> nodeColumns;
    nodeColumns.reserve(nodeAliases_.size());
    for (const int32_t alias : nodeAliases_) {
      auto column =
          std::dynamic_pointer_cast<execution::IVertexColumn>(ctx.get(alias));
      if (column == nullptr || column->size() != rowCount) {
        THROW_RUNTIME_ERROR(
            "Anchored ownership filter received an invalid node column for " +
            targetName_);
      }
      nodeColumns.push_back(std::move(column));
    }

    std::vector<std::shared_ptr<execution::IEdgeColumn>> relColumns;
    relColumns.reserve(relAliases_.size());
    for (const int32_t alias : relAliases_) {
      auto column =
          std::dynamic_pointer_cast<execution::IEdgeColumn>(ctx.get(alias));
      if (column == nullptr || column->size() != rowCount) {
        THROW_RUNTIME_ERROR(
            "Anchored ownership filter received an invalid relationship "
            "column for " +
            targetName_);
      }
      relColumns.push_back(std::move(column));
    }

    struct DerivationLess {
      bool operator()(const PatternMaterializedIndex::Derivation& lhs,
                      const PatternMaterializedIndex::Derivation& rhs) const {
        if (lhs.nodeVids != rhs.nodeVids) {
          return lhs.nodeVids < rhs.nodeVids;
        }
        if (lhs.nodeLabels != rhs.nodeLabels) {
          return lhs.nodeLabels < rhs.nodeLabels;
        }
        return lhs.relationIdentities < rhs.relationIdentities;
      }
    };

    const auto changedEdges = state_->changedEdges;
    std::set<PatternMaterializedIndex::Derivation, DerivationLess> seen;
    std::vector<size_t> retained;
    retained.reserve(rowCount);
    for (size_t row = 0; row < rowCount; ++row) {
      PatternMaterializedIndex::Derivation derivation;
      derivation.relationIdentities.reserve(relColumns.size());
      for (const auto& column : relColumns) {
        auto identity =
            ResolvePhysicalEdgeIdentity(*reader, column->get_edge(row));
        if (!identity.has_value()) {
          THROW_RUNTIME_ERROR(
              "Anchored ownership filter could not resolve a physical "
              "relationship identity for " +
              targetName_);
        }
        derivation.relationIdentities.push_back(*identity);
      }

      const auto current =
          changedEdges->find(derivation.relationIdentities[eventRelPos_]);
      if (current == changedEdges->end()) {
        THROW_RUNTIME_ERROR(
            "Anchored ownership filter lost its event relationship for " +
            targetName_);
      }
      std::pair<uint64_t, size_t> owner{current->second, eventRelPos_};
      for (size_t relPos = 0; relPos < derivation.relationIdentities.size();
           ++relPos) {
        const auto changed =
            changedEdges->find(derivation.relationIdentities[relPos]);
        if (changed != changedEdges->end()) {
          owner = std::min(
              owner, std::pair<uint64_t, size_t>{changed->second, relPos});
        }
      }
      if (owner != std::pair<uint64_t, size_t>{current->second, eventRelPos_}) {
        continue;
      }

      derivation.nodeVids.reserve(nodeColumns.size());
      derivation.nodeLabels.reserve(nodeColumns.size());
      for (const auto& column : nodeColumns) {
        const auto vertex = column->get_vertex(row);
        derivation.nodeVids.push_back(vertex.vid());
        derivation.nodeLabels.push_back(vertex.label());
      }
      if (seen.emplace(std::move(derivation)).second) {
        retained.push_back(row);
      }
    }
    ctx.reshuffle(retained);
    return ctx;
  }

 private:
  std::string targetName_;
  size_t eventRelPos_;
  std::vector<int32_t> nodeAliases_;
  std::vector<int32_t> relAliases_;
  std::shared_ptr<AnchoredOwnershipFilterState> state_;
};

void SetAstContextMetaTag(execution::ContextMeta& meta,
                          const common::PatternIR& pattern, uint32_t tag);

void OverrideAstProperty(::common::Expression& expr,
                         const std::vector<uint32_t>& tags,
                         const std::string& propertyName,
                         const Property& value);

Property EvalAstContribution(
    const common::PatternIR& pattern,
    const PatternMaterializedIndex::AggregateColumnInfo& col,
    const PatternMaterializedIndex::Derivation& deriv,
    const execution::BindedExprBase& bound);

struct UndirectedCountShape {
  size_t left, right, middle, outer;
};

template <typename Hops>
std::optional<UndirectedCountShape> UndirectedTwoHopCountShape(
    const common::PatternIR& pattern, const Hops& hops,
    const std::vector<std::vector<label_t>>& labels,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns,
    uint32_t anchor) {
  if (pattern.nodesInfo.size() != 3 || pattern.relsInfo.size() != 2 ||
      hops.size() != 2 || labels.size() != 3 || anchor >= labels.size() ||
      columns.empty())
    return std::nullopt;
  for (size_t i = 0; i < 2; ++i) {
    const auto& rel = pattern.relsInfo[i];
    if (rel.relType != common::QueryRelType::NON_RECURSIVE ||
        rel.edgeType != common::EdgeType::UNDIRECTED ||
        rel.relLabels.size() != 1 || rel.srcNodeIdx == rel.dstNodeIdx ||
        hops[i].edge_labels.size() != 1 ||
        hops[i].physical_label_pairs.size() != 1)
      return std::nullopt;
  }
  if (std::any_of(labels.begin(), labels.end(),
                  [](const auto& l) { return l.size() != 1; }) ||
      std::any_of(columns.begin(), columns.end(), [](const auto& col) {
        return col.funcType != AggregateFuncType::kCount || col.astExpr ||
               col.isFinalizer || col.sourcePropId != kSourcePropIsOid ||
               !col.labelCheckNodePos.empty() || col.targetPropId < 0 ||
               col.targetType != DataTypeId::kInt64;
      }))
    return std::nullopt;
  auto other = [](const auto& rel, uint32_t node) {
    return rel.srcNodeIdx == node   ? rel.dstNodeIdx
           : rel.dstNodeIdx == node ? rel.srcNodeIdx
                                    : UINT32_MAX;
  };
  size_t right = other(pattern.relsInfo[0], anchor) == UINT32_MAX ? 1 : 0;
  size_t left = 1 - right;
  const auto middle = other(pattern.relsInfo[right], anchor);
  const auto outer = other(pattern.relsInfo[left], middle);
  if (middle >= labels.size() || outer >= labels.size() || outer == anchor ||
      other(pattern.relsInfo[left], anchor) != UINT32_MAX)
    return std::nullopt;
  return UndirectedCountShape{left, right, middle, outer};
}

}  // namespace fill_detail

std::vector<AggregatedTargetRow> MatchDegreeCountFastPath(
    const EdgeChange* changes, size_t numChanges,
    const common::PatternIR& patternIr, const CompiledTraversalPlan& traversal,
    const std::vector<PatternMaterializedIndex::AggregateColumnInfo>& columns,
    bool anchorIsEventSrc, label_t anchorLabel, size_t anchorVertexCount,
    size_t maxWorkers);

}  // namespace neug
