// this class will inheritate from graph_planner.h. and it implement the
// function of compilePlan by using the GDatabase, just like the behaviors in
// GOpt.Query test
#pragma once

#include <map>
#include <memory>
#include <optional>
#include <string>

#include <yaml-cpp/yaml.h>
#include "neug/compiler/common/case_insensitive_map.h"
#include "neug/compiler/common/pattern_ir.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/metadata_registry.h"
#include "neug/compiler/planner/graph_planner.h"

namespace neug {

/**
 * @brief GOptPlanner is an implementation of IGraphPlanner that uses the GOpt
 * optimization framework to compile Cypher queries into executable physical
 * plans.
 * @note GOptPlanner is not thread-safe. Concurrent access to its methods
 * should be synchronized externally.
 * compilePlan: need read-lock.
 * update_meta/update_statistics: need write-lock.
 */
class GOptPlanner : public neug::IGraphPlanner {
 public:
  GOptPlanner() : IGraphPlanner() {
    database = std::make_unique<neug::main::MetadataManager>();
    ctx = std::make_unique<neug::main::ClientContext>(database.get());
    neug::main::MetadataRegistry::registerMetadata(database.get());
  }

  ~GOptPlanner() override {
    if (neug::main::MetadataRegistry::getMetadataQuietly() == database.get())
      neug::main::MetadataRegistry::clearMetadata();
  }

  // Must be set by the embedding runtime (NeugDB) so that compiler-side catalog
  // metadata (e.g. indexes) can be recovered across restarts.
  void set_catalog_directory(std::string directory) {
    database->setCatalogDirectory(std::move(directory));
  }

  main::MetadataManager* getMetadataManager() const { return database.get(); }
  main::ClientContext* getClientContext() const { return ctx.get(); }

  inline std::string type() const override { return "gopt"; }

  result<std::pair<physical::PhysicalPlan, std::string>> compilePlan(
      const std::string& query) override;

  result<physical::PhysicalPlan> compileMaterializedSource(
      const std::string& query, bool bagProof = false,
      const std::vector<std::string>& keyLabels = {}) override;

  struct SourceDependencies {
    common::PatternIR pattern;
    size_t positiveNodes = 0;
    size_t positiveRels = 0;
    bool singleQueryPart = false;
    // A single regular MATCH region whose grouped result has no post-filter,
    // order, or row limit. Its aggregate rows are exactly the pattern rows.
    bool plainAggregateMatch = false;
    bool hasMatchPredicate = false;
    bool hasRecursivePredicate = false;
    bool hasRecursiveNodePredicate = false;
    // Positive recursive occurrences in merged PatternIR order.
    std::map<size_t, std::pair<uint32_t, uint32_t>> recursiveBounds;
    // Proven independent carrier groups: a direct property SUM/COUNT, or a
    // recursive source whose DISTINCT boundaries all retain the carrier key.
    bool partitionedNodeAggregate = false;
    // A two-key aggregate whose complete groups are owned by the first key.
    bool partitionedPairAggregate = false;
    // Exact bag-preserving, predicate-free, directed two-hop relation whose
    // output is only the primary keys of its path endpoints.
    bool simpleTwoHopDerivedRel = false;
    // Proven bag-preserving carrier MATCH, transparent WITH, then a plain
    // path COUNT. The runtime additionally checks topology and storage types.
    std::optional<size_t> carrierCountRel;
    // For a plain COUNT of a mandatory path node, retain the counted node so
    // equivalent carrier paths can share one maintenance pass.
    std::optional<size_t> carrierCountNode;
    // Aggregating before the carrier join does not multiply the value by
    // parallel carrier edges. Label-only positive dyadic SUMs use exact
    // integer units and the same path-delta machinery as COUNT.
    bool carrierAfterAggregate = false;
    struct LabelWeight {
      std::vector<common::table_id_t> labels;
      int64_t units;
    };
    std::vector<LabelWeight> carrierWeights;
    double carrierWeightUnit = 1.0;
    // A second INT64 aggregate over the same mandatory carrier path. The
    // primary COUNT owns group presence; these exact 0/1 label weights count
    // a subset of its rows.
    std::vector<LabelWeight> carrierSecondaryWeights;
    struct RecursiveDistinctCount { size_t node, relationship; uint32_t upper; };
    std::optional<RecursiveDistinctCount> recursiveDistinctCount;
    // Proven single directed hop, COUNT(mandatory endpoint), with one
    // endpoint timestamp property strictly before a constant timestamp.
    struct FilteredNodeCount {
      size_t node;
      std::string property;
      std::string before;
      std::optional<std::string> after;
      bool afterInclusive = false;
    };
    std::optional<FilteredNodeCount> filteredNodeCount;
    // One or two directed hops from the key to a node property MIN/MAX,
    // with no filters or additional projections. Runtime checks physical types.
    struct DirectNodeExtremum {
      size_t valueNode;
      std::string property;
      bool minimum;
      std::optional<size_t> middleNode;
      bool valueOnEdge = false;
    };
    std::optional<DirectNodeExtremum> directNodeExtremum;
    // Proven two directed hops from one message to its creator and tag.
    // The runtime validates physical labels and property storage before using
    // this proof to maintain a filtered COUNT by edge deltas.
    struct FilteredTwoHopCount {
      size_t messageNode, tagNode, creatorRel, tagRel;
      std::string tagProperty, tagValue;
      std::string timestampProperty, before;
      std::optional<std::string> after;
      bool afterInclusive = false;
      bool distinct = false;
    };
    std::optional<FilteredTwoHopCount> filteredTwoHopCount;
    // A carrier relationship key0 -> key1 carried by a transparent WITH,
    // then one MATCH of a directed relationship from each key to a shared
    // node, returning COUNT of those pairs and MIN of the absolute gap of one
    // numeric property of the two side relationships
    // (CASE WHEN x >= y THEN x - y ELSE y - x END). Structural only: table,
    // property and variable names do not matter. The runtime still validates
    // physical tables, property types and values.
    struct PairGapCountMin {
      size_t carrierRel = 0;
      size_t sideRels[2] = {0, 0};  // key0 -> shared, key1 -> shared
      size_t shared = 0;
      std::string property;          // the side relationships' property
      size_t countOutput = 0, minOutput = 0;  // result columns
    };
    std::optional<PairGapCountMin> pairGapCountMin;
    // COUNT of a message node m per key k over
    //   (k)<-[creator]-(m)-[reply*0..]->(root)
    // filtered by exactly m.content IS NOT NULL [AND m.content <> ''] AND
    // m.length < integer AND m.date > timestamp AND root.language IN
    // [string, ...] (any property names). The recursive step is unbounded and
    // unfiltered. Structural only; the runtime validates labels (root label
    // one of m's two labels), physical tables and property types.
    struct ReplyTreeCount {
      size_t message = 0, root = 0, creatorRel = 0, replyRel = 0;
      std::string content, length, date, language;
      bool nonemptyContent = false;
      int64_t lengthLimit = 0;
      std::string createdAfter;
      std::vector<std::string> languages;
    };
    std::optional<ReplyTreeCount> replyTreeCount;
    // A SUM of strictly positive label-only weights per carrier edge
    // key0 -> key1 over interactions inside threads of a time window:
    //   MATCH (key0)-[carrier]->(key1) WITH key0, key1
    //   MATCH (key0)<-[creator]-(m1)-[reply]-(m2)-[creator]->(key1)
    //   WITH key0, key1, m1, m2
    //   MATCH (m1)-[reply*0..]->(root)<-[contains]-(holder)
    //   WHERE holder.date >= t0 AND holder.date <= t1
    // (any names). Every source row's keys create messages that reach a root
    // contained by a holder in the window. Structural only; the runtime
    // validates labels and physical tables.
    struct WindowedThreadSum {
      size_t carrierRel = 0, creatorRels[2] = {0, 0}, replyRel = 0;
      size_t rootReplyRel = 0, containerRel = 0;
      size_t messages[2] = {0, 0}, root = 0, holder = 0;
      std::string dateProperty, from, through;
    };
    std::optional<WindowedThreadSum> windowedThreadSum;
    // A derived REL whose rows are the edges of one directed relationship
    // between the two keys, filtered by a single equality between the ends of
    // two directed chains that leave the keys and share no node, and whose
    // values are properties of that relationship. A change then decides only
    // the endpoint pairs it reaches. The runtime validates physical tables.
    struct EndpointPairJoin {
      struct Hop { size_t rel; bool forward; };  // forward: key side is the source
      size_t rel = 0;
      std::vector<Hop> chains[2];
      size_t ends[2] = {0, 0};
      std::string endProperties[2];
      std::vector<std::string> values;
    };
    std::optional<EndpointPairJoin> endpointPairJoin;
    std::vector<size_t> keys;
    std::unordered_set<std::string> properties;
  };
  SourceDependencies materializedSourceDependencies(const std::string& query,
                                                    size_t keyCount);

  result<physical::PhysicalPlan> compileKeyedMaterializedSource(
      const std::string& query, bool bagProof,
      const std::vector<std::string>& keyLabels);

  result<AnchoredMatchPlan> compileAnchoredMatchPlan(
      const std::string& sourceQuery,
      const std::string& anchorRelUniqueName,
      uint64_t anchorCardinality = 1) override;

  void update_meta(const YAML::Node& schema_yaml_node) override;

  void update_statistics(const std::string& graph_statistic_json) override;

  AccessMode analyzeMode(const std::string& query) const override;

 private:
  result<physical::PhysicalPlan> compileSourceImpl(
      const std::string&, bool, const std::vector<std::string>&, bool);
  std::unique_ptr<neug::main::MetadataManager> database;
  std::unique_ptr<neug::main::ClientContext> ctx;

 private:
  // return string pattern of update operators
  const common::case_insensitve_set_t& getUpdateOpTokens() const;
  const common::case_insensitve_set_t& getSchemaOpTokens() const;
};

}  // namespace neug
