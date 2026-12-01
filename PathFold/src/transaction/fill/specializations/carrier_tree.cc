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
#include "../maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;


bool PatternMaterializedIndex::RefreshRecursiveDistinctCounts(
    PropertyGraph& graph, timestamp_t ts, UpdateTransaction* txn,
    size_t& evaluated_rows) {
  auto& r = *source_runtime_;
  if (r.distinctPath.empty() || !txn ||
      neug::fill::env(neug::fill::Flag::DisableRecursiveDistinctCount))
    return false;
  const auto started = std::chrono::steady_clock::now();
  const auto [source_label, destination_label] = r.pairs.front();
  const auto roots = r.pathHops(r.distinctPath[0], false, graph, ts, pattern_ir_);
  const auto children = r.pathHops(r.distinctPath[1], false, graph, ts, pattern_ir_);
  const auto authors = r.pathHops(r.distinctPath[2], false, graph, ts, pattern_ir_);
  if (r.forestRootTerminal && !r.forestProofReady) {
    r.parentCounts.clear();
    r.nonFunctionalParents = 0;
    for (const auto& hop : children)
      if (!r.parentCounts.contains(hop.to)) r.parentCounts[hop.to].resize(graph.LidNum(hop.to), 0);
    const auto parents = r.pathHops(r.distinctPath[1], true, graph, ts, pattern_ir_);
    for (auto& [label, counts] : r.parentCounts)
      graph.GetVertexSet(label, ts).foreach_vertex([&](vid_t vertex) {
        for (const auto& hop : parents)
          if (hop.from == label) counts[vertex] += count_visible_neighbors(hop.view.get_edges(vertex));
        r.nonFunctionalParents += counts[vertex] > 1;
      });
    r.forestProofReady = true;
  }
  // Roots cannot be recursive children. Together with globally unique
  // parents this proves that reachable paths form disjoint trees, including
  // after mutations. Other graphs retain the exact DISTINCT traversal.
  const bool forest = r.forestRootTerminal && r.forestProofReady && r.nonFunctionalParents == 0;
  const auto existing = graph.GetGenericOutgoingGraphView(source_label, destination_label, r.target, ts);
  const auto schema = graph.schema().get_edge_schema(source_label, destination_label, r.target);
  const auto names = graph.schema().get_edge_property_names(source_label, destination_label, r.target);
  std::vector<EdgeDataAccessor> accessors;
  std::vector<int> properties;
  for (const auto& name : names) {
    properties.push_back(schema->get_property_index(name));
    accessors.push_back(graph.GetEdgeDataAccessor(source_label, destination_label, r.target, name));
  }
  struct Update { vid_t source, destination; int32_t offset; int property; Property value; };
  struct Result {
    size_t rows = 0;
    std::vector<std::tuple<vid_t, vid_t, int32_t>> removed;
    std::vector<Update> updates;
    std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> added;
  };
  std::vector<vid_t> sources;
  for (auto source : r.affected[source_label])
    if (graph.IsValidLid(source_label, source, ts)) sources.push_back(source);
  std::atomic<size_t> next{0};
  const auto workers_count = std::min<size_t>(std::max<size_t>(1, max_maintenance_workers_),
                                             std::max<size_t>(1, sources.size() / 32));
  // Keep one set of append buffers per worker. Per-carrier vectors created
  // tens of thousands of small allocations and serial remote frees.
  std::vector<Result> results(workers_count);
  std::vector<std::exception_ptr> errors(workers_count);
  auto worker = [&](size_t id) {
    try {
      struct Message { label_t label; vid_t vertex; uint32_t depth; };
      std::vector<Message> queue;
      phmap::flat_hash_set<uint64_t> seen;
      phmap::flat_hash_map<vid_t, int64_t> counts;
      std::vector<vid_t> creators;
      auto& result = results[id];
      auto enqueue = [&](label_t label, vid_t vertex, uint32_t depth) {
        if (seen.insert((uint64_t(label) << 32) | vertex).second)
          queue.push_back({label, vertex, depth});
      };
      for (;;) {
        const auto index = next.fetch_add(1, std::memory_order_relaxed);
        if (index >= sources.size()) break;
        const auto source = sources[index];
        queue.clear(); seen.clear(); counts.clear();
        for (const auto& hop : roots)
          for (auto root : hop.view.get_edges(source)) enqueue(hop.to, root, 0);
        // Multi-source BFS gives the shortest qualifying depth for each
        // (label, VID). DISTINCT removes both parallel paths and shared roots.
        for (size_t at = 0; at < queue.size(); ++at) {
          const auto message = queue[at];
          if (r.nodeLabels[r.distinctPath[1].to].contains(message.label)) {
            creators.clear();
            for (const auto& hop : authors)
              if (hop.from == message.label)
                for (auto author : hop.view.get_edges(message.vertex)) creators.push_back(author);
            std::sort(creators.begin(), creators.end());
            creators.erase(std::unique(creators.begin(), creators.end()), creators.end());
            for (auto author : creators) ++counts[author];
          }
          if (message.depth >= r.distinctUpper) continue;
          for (const auto& hop : children)
            if (hop.from == message.label)
              for (auto child : hop.view.get_edges(message.vertex)) {
                if (forest) queue.push_back({hop.to, child, message.depth + 1});
                else enqueue(hop.to, child, message.depth + 1);
              }
        }
        result.rows += counts.size();
        auto expected = [&](int64_t count, size_t property) {
          if (names[property] == row_count_column_) return Property::from_int64(1);
          if (std::find(r.columns.begin(), r.columns.end(), names[property]) != r.columns.end())
            return Property::from_int64(count);
          return get_default_value(schema->properties[property].id());
        };
        const auto adjacent = existing.get_edges(source);
        for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
          const auto found = counts.find(edge.get_vertex());
          if (found == counts.end() || found->second < 0) {
            result.removed.emplace_back(source, edge.get_vertex(), edge.get_offset());
            continue;
          }
          for (size_t property = 0; property < names.size(); ++property) {
            const auto value = expected(found->second, property);
            if (accessors[property].get_data(edge) != value)
              result.updates.push_back({source, edge.get_vertex(), edge.get_offset(), properties[property], value});
          }
          found->second = -1;
        }
        for (const auto& [destination, count] : counts) {
          if (count < 0) continue;
          std::vector<Property> values;
          for (size_t property = 0; property < names.size(); ++property) values.push_back(expected(count, property));
          result.added.emplace_back(source, destination, std::move(values));
        }
        // A large forum must not make every subsequent tiny forum clear a
        // large hash control array. Keep bounded scratch between carriers.
        if (seen.capacity() > 2048) phmap::flat_hash_set<uint64_t>().swap(seen);
        if (counts.capacity() > 1024) phmap::flat_hash_map<vid_t, int64_t>().swap(counts);
      }
    } catch (...) { errors[id] = std::current_exception(); }
  };
  std::vector<std::jthread> workers;
  for (size_t i = 1; i < workers_count; ++i) workers.emplace_back(worker, i);
  worker(0);
  for (auto& thread : workers) thread.join();
  for (const auto& error : errors) if (error) std::rethrow_exception(error);
  const auto counted = std::chrono::steady_clock::now();
  std::map<int, std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>> updates;
  std::vector<std::tuple<vid_t, vid_t, std::vector<Property>>> additions;
  for (auto& result : results) {
    evaluated_rows += result.rows;
    for (const auto& [source, destination, offset] : result.removed)
      if (!txn->DeleteEdge(source_label, source, destination_label, destination, r.target, offset, -1))
        THROW_RUNTIME_ERROR("Recursive DISTINCT edge deletion failed");
    for (const auto& change : result.updates)
      updates[change.property].emplace_back(change.source, change.destination, change.offset, change.value);
    for (auto& added : result.added) additions.push_back(std::move(added));
  }
  for (const auto& [property, values] : updates)
    if (!txn->UpdateEdgePropertyBatch(source_label, destination_label, r.target, property, values,
                                      max_maintenance_workers_))
      THROW_RUNTIME_ERROR("Recursive DISTINCT property update failed");
  if (!additions.empty()) {
    const auto status = txn->BatchAddEdges(source_label, destination_label, r.target, additions);
    if (!status.ok()) THROW_RUNTIME_ERROR(status.ToString());
  }
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "RecursiveDistinctProfile target=" << target_name_ << " keys=" << sources.size()
              << " rows=" << evaluated_rows << " workers=" << workers_count << " forest=" << forest
              << " count_diff_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(counted - started).count()
              << " write_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - counted).count();
  if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "recursive_distinct", 0, evaluated_rows);
  return true;
}

bool PatternMaterializedIndex::CollectCarrierPathDeltas(
    PropertyGraph& graph, timestamp_t ts, const EdgeChangeBatch& changes) {
  auto& r = *source_runtime_;
  const auto started = std::chrono::steady_clock::now();
  const auto& table = changes.front().identity;
  auto fallback = [&]() {
    r.countDeltaReady = false;
    r.countDeltas.clear();
    r.secondaryCountDeltas.clear();
    r.carrierPairsReady = false;
    r.pathCountsReady = false;
    return false;
  };
  if ((!r.countDeltaReady &&
       std::any_of(r.affected.begin(), r.affected.end(),
                   [](const auto& entry) { return !entry.second.empty(); })) ||
      table.edgeLabel == r.target ||
      neug::fill::env(neug::fill::Flag::DisableCarrierPathDelta))
    return fallback();
  const auto [src_label, dst_label] = r.pairs.front();
  auto pack = [](vid_t src, vid_t dst) { return (uint64_t(src) << 32) | uint64_t(dst); };
  using Hops = std::vector<std::vector<SourceRuntime::Hop>>;
  Hops forward(r.countPath.size()), backward(r.countPath.size());
  size_t occurrences = 0;
  for (size_t i = 0; i < r.countPath.size(); ++i) {
    forward[i] = r.pathHops(r.countPath[i], false, graph, ts, pattern_ir_);
    backward[i] = r.pathHops(r.countPath[i], true, graph, ts, pattern_ir_);
    for (const auto& hop : forward[i])
      if (hop.edge == table.edgeLabel &&
          (hop.outgoing ? hop.from : hop.to) == table.srcLabel &&
          (hop.outgoing ? hop.to : hop.from) == table.dstLabel) ++occurrences;
  }
  phmap::flat_hash_map<uint64_t, size_t> changed_counts;
  struct ChangedOwner { vid_t destination = 0; uint32_t epoch = 0; size_t count = 0; };
  struct Scratch {
    bool leased = false;
    uint32_t epoch = 0;
    std::vector<ChangedOwner> owners;
    std::vector<int64_t> values;
    std::vector<uint64_t> touched;
  };
  static thread_local Scratch reusable;
  Scratch nested;
  auto& scratch = reusable.leased ? nested : reusable;
  scratch.leased = true;
  struct Lease {
    Scratch& scratch;
    size_t values = 0, words = 0;
    bool dirty = false;
    ~Lease() {
      if (dirty) {
        std::fill_n(scratch.values.data(), values, int64_t{0});
        std::fill_n(scratch.touched.data(), words, uint64_t{0});
      }
      scratch.leased = false;
    }
  } lease{scratch};
  const size_t domain = graph.LidNum(table.srcLabel);
  const bool dense_owners = occurrences > 1 && domain != 0 && domain <= (size_t{1} << 25) &&
                            domain <= std::max<size_t>(1 << 20, changes.size() * 16);
  if (dense_owners && scratch.owners.size() < domain) scratch.owners.resize(domain);
  if (dense_owners && ++scratch.epoch == 0) {
    for (auto& owner : scratch.owners) owner.epoch = 0;
    ++scratch.epoch;
  }
  auto* owners = scratch.owners.data();
  const auto epoch = scratch.epoch;
  if (occurrences > 1 && !dense_owners) changed_counts.reserve(changes.size());
  for (const auto& change : changes) {
    const auto& edge = change.identity;
    if (std::tie(edge.edgeLabel, edge.srcLabel, edge.dstLabel) !=
        std::tie(table.edgeLabel, table.srcLabel, table.dstLabel) ||
        change.kind != changes.front().kind || edge.oeOffset < 0)
      return fallback();
    if (dense_owners && edge.src >= domain) return fallback();
    if (occurrences > 1 && !dense_owners) ++changed_counts[pack(edge.src, edge.dst)];
  }
  if (dense_owners) {
    const auto count_workers = std::min({std::max<size_t>(1, max_maintenance_workers_), domain,
                                        std::max<size_t>(1, changes.size() / 4096)});
    const auto block = (domain + count_workers - 1) / count_workers;
    std::vector<std::vector<const PhysicalEdgeIdentity*>> buckets(count_workers);
    for (auto& bucket : buckets) bucket.reserve(changes.size() / count_workers + 1);
    for (const auto& change : changes)
      buckets[size_t(change.identity.src) / block].push_back(&change.identity);
    std::vector<phmap::flat_hash_map<uint64_t, size_t>> exceptions(count_workers);
    std::vector<std::exception_ptr> failures(count_workers);
    auto count = [&](size_t worker) {
      try {
        // VID ranges give each worker exclusive ownership of its counters,
        // including parallel edges and messages with several authors.
        for (const auto* edge : buckets[worker]) {
          auto& owner = owners[edge->src];
          if (owner.epoch != epoch) { owner.destination = edge->dst; owner.count = 1; owner.epoch = epoch; }
          else if (owner.destination == edge->dst) ++owner.count;
          else ++exceptions[worker][pack(edge->src, edge->dst)];
        }
      } catch (...) { failures[worker] = std::current_exception(); }
    };
    std::vector<std::jthread> workers;
    for (size_t worker = 1; worker < count_workers; ++worker) workers.emplace_back(count, worker);
    count(0);
    for (auto& worker : workers) worker.join();
    for (const auto& failure : failures) if (failure) std::rethrow_exception(failure);
    for (const auto& local : exceptions)
      for (const auto& [key, value] : local) changed_counts[key] += value;
  }
  r.prepareCarrierPairs(graph, ts);
  const auto pair_count = r.carrierKeyOrder.size();
  const bool dense = r.secondaryColumn.empty() && changes.size() >= 4096 && pair_count &&
      pair_count <= changes.size() * 8 && pair_count <= (size_t{1} << 24);
  auto workers_count = std::min<size_t>(std::max<size_t>(1, max_maintenance_workers_),
                                       std::max<size_t>(1, changes.size() / 512));
  if (dense) workers_count = std::min(workers_count,
      std::max<size_t>(1, (size_t{128} << 20) / (pair_count * sizeof(int64_t))));
  std::vector<phmap::flat_hash_map<uint64_t, int64_t>> partial(workers_count);
  std::vector<phmap::flat_hash_map<uint64_t, int64_t>> secondary_partials(
      r.secondaryColumn.empty() ? 0 : workers_count);
  std::vector<phmap::flat_hash_map<uint64_t, int64_t>> path_partials(r.pathCountsReady ? workers_count : 0);
  const auto words = (pair_count + 63) / 64;
  if (dense) {
    lease.values = workers_count * pair_count;
    lease.words = workers_count * words;
    if (scratch.values.size() < lease.values) scratch.values.resize(lease.values, 0);
    if (scratch.touched.size() < lease.words) scratch.touched.resize(lease.words, 0);
    lease.dirty = true;
  }
  auto* dense_values = scratch.values.data();
  auto* touched = scratch.touched.data();
  const auto prepared = std::chrono::steady_clock::now();
  std::vector<std::exception_ptr> errors(workers_count);
  std::atomic<bool> supported{true};
  struct Occurrence { size_t position; bool outgoing; label_t from, to; };
  std::vector<Occurrence> active_occurrences;
  for (size_t position = 0; position < forward.size(); ++position)
    for (const auto& hop : forward[position])
      if (hop.edge == table.edgeLabel &&
          (hop.outgoing ? hop.from : hop.to) == table.srcLabel &&
          (hop.outgoing ? hop.to : hop.from) == table.dstLabel)
        active_occurrences.push_back({position, hop.outgoing, hop.from, hop.to});
  size_t source_accesses = 0, destination_accesses = 0;
  for (const auto& occurrence : active_occurrences) {
    if (occurrence.position) (occurrence.outgoing ? source_accesses : destination_accesses)++;
    if (occurrence.position + 1 < forward.size()) (occurrence.outgoing ? destination_accesses : source_accesses)++;
  }
  const bool order_by_source = source_accesses >= destination_accesses;
  const size_t key_domain = graph.LidNum(order_by_source ? table.srcLabel : table.dstLabel);
  std::vector<std::vector<const PhysicalEdgeIdentity*>> locality(workers_count);
  bool local_ranges = changes.size() >= 4096 && workers_count > 1 && key_domain;
  if (local_ranges) {
    const auto ideal = (changes.size() + workers_count - 1) / workers_count;
    for (auto& bucket : locality) bucket.reserve(ideal);
    for (const auto& change : changes) {
      const auto key = order_by_source ? change.identity.src : change.identity.dst;
      if (key >= key_domain) return fallback();
      locality[size_t(key) * workers_count / key_domain].push_back(&change.identity);
    }
    for (const auto& bucket : locality) local_ranges &= bucket.size() <= 2 * ideal;
  }
  auto run = [&](size_t worker) {
    try {
      using Edge = std::tuple<label_t, label_t, label_t, vid_t, vid_t>;
      std::array<Edge, 3> path;
      std::array<label_t, 4> labels{};
      auto& deltas = partial[worker];
      std::vector<const PhysicalEdgeIdentity*> scattered;
      auto& events = local_ranges ? locality[worker] : scattered;
      const auto begin = changes.size() * worker / workers_count;
      const auto end = changes.size() * (worker + 1) / workers_count;
      if (!local_ranges) {
        events.reserve(end - begin);
        for (size_t i = begin; i < end; ++i) events.push_back(&changes[i].identity);
      }
      // Keep pointer-chasing through sampled adjacency lists spatially local
      // without copying event payloads or sorting the whole batch serially.
      if (events.size() >= 256)
        std::sort(events.begin(), events.end(), [&](const auto* a, const auto* b) {
          return order_by_source ? std::tie(a->src, a->dst) < std::tie(b->src, b->dst)
                                 : std::tie(a->dst, a->src) < std::tie(b->dst, b->src);
        });
      for (size_t event = 0; event < events.size(); ++event) {
        if (event + 16 < events.size()) {
          const auto& future = *events[event + 16];
          for (const auto& occurrence : active_occurrences) {
            if (occurrence.position)
              for (const auto& hop : backward[occurrence.position - 1])
                if (hop.from == occurrence.from)
                  __builtin_prefetch(hop.view.get_edges(occurrence.outgoing ? future.src : future.dst).start_ptr, 0, 1);
            if (occurrence.position + 1 < forward.size())
              for (const auto& hop : forward[occurrence.position + 1])
                if (hop.from == occurrence.to)
                  __builtin_prefetch(hop.view.get_edges(occurrence.outgoing ? future.dst : future.src).start_ptr, 0, 1);
          }
        }
        const auto& changed = *events[event];
        for (const auto& active : active_occurrences) {
          const auto occurrence = active.position;
          const auto from_label = active.from, to_label = active.to;
          const bool out = active.outgoing;
          labels[r.countPath[occurrence].from] = from_label;
          labels[r.countPath[occurrence].to] = to_label;
          path[occurrence] = Edge{changed.edgeLabel, changed.srcLabel, changed.dstLabel, changed.src, changed.dst};
          const auto left_vertex = out ? changed.src : changed.dst;
          const auto right_vertex = out ? changed.dst : changed.src;
          auto emit = [&](label_t label, vid_t vertex, vid_t source) {
              if (label != dst_label) return;
              const auto key = pack(source, vertex);
              if (r.pathCountsReady) {
                auto& count = path_partials[worker][key];
                if (count == std::numeric_limits<int64_t>::max()) THROW_RUNTIME_ERROR("Path COUNT delta overflow");
                ++count;
              }
              if (const auto found = r.carrierPairKeys.find(key);
                  found != r.carrierPairKeys.end() && r.carrierActive[found->second]) {
                auto& count = dense ? dense_values[worker * pair_count + found->second] : deltas[key];
                const auto contribution = r.contribution(labels);
                if (count > r.maxUnits() - contribution)
                  THROW_RUNTIME_ERROR("Carrier delta COUNT overflow");
                if (dense && count == 0)
                  touched[worker * words + found->second / 64] |= uint64_t{1} << (found->second % 64);
                count += contribution;
                if (!r.secondaryColumn.empty()) {
                  const auto weight = r.secondaryContribution(labels);
                  if (weight) {
                    auto& secondary = secondary_partials[worker][key];
                    if (secondary > std::numeric_limits<int64_t>::max() - weight)
                      THROW_RUNTIME_ERROR("Carrier secondary delta overflow");
                    secondary += weight;
                  }
                }
              }
          };
          auto step_right = [&](size_t depth, label_t label, vid_t vertex, auto&& next) {
            for (const auto& hop : forward[depth]) {
              if (hop.from != label) continue;
              for (auto neighbor : hop.view.get_edges(vertex)) {
                const Edge identity = hop.outgoing
                    ? Edge{hop.edge, hop.from, hop.to, vertex, neighbor}
                    : Edge{hop.edge, hop.to, hop.from, neighbor, vertex};
                for (size_t earlier = 0; earlier < depth; ++earlier)
                  if (path[earlier] == identity) { supported.store(false); return; }
                path[depth] = identity;
                labels[r.countPath[depth].to] = hop.to;
                next(hop.to, neighbor);
              }
            }
          };
          auto finish_left = [&](label_t label, vid_t source) {
            if (label != src_label) return;
            auto finish = [&](label_t end_label, vid_t destination) { emit(end_label, destination, source); };
            if (occurrence + 1 == forward.size()) finish(to_label, right_vertex);
            else if (occurrence + 2 == forward.size())
              step_right(occurrence + 1, to_label, right_vertex, finish);
            else step_right(occurrence + 1, to_label, right_vertex,
                [&](label_t middle_label, vid_t middle) {
                  step_right(occurrence + 2, middle_label, middle, finish);
                });
          };
          auto step_left = [&](size_t depth, label_t label, vid_t vertex, auto&& next) {
            for (const auto& hop : backward[depth]) {
              if (hop.from != label) continue;
              phmap::flat_hash_map<vid_t, size_t> skipped;
              vid_t first_skipped = kInvalidVid;
              size_t first_skipped_count = 0;
              for (auto neighbor : hop.view.get_edges(vertex)) {
                const auto src = hop.outgoing ? vertex : neighbor;
                const auto dst = hop.outgoing ? neighbor : vertex;
                const auto sl = hop.outgoing ? hop.from : hop.to;
                const auto dl = hop.outgoing ? hop.to : hop.from;
                const Edge identity{hop.edge, sl, dl, src, dst};
                for (size_t later = depth + 1; later <= occurrence; ++later)
                  if (path[later] == identity) { supported.store(false); return; }
                // Assign a witness touched at several occurrences to its
                // earliest changed occurrence. Equal parallel edges have the
                // same contribution here, so subtract their changed count.
                if (hop.edge == table.edgeLabel && sl == table.srcLabel && dl == table.dstLabel) {
                  size_t changed_count = 0;
                  if (dense_owners && owners[src].epoch == epoch && owners[src].destination == dst) changed_count = owners[src].count;
                  else if (const auto found = changed_counts.find(pack(src, dst)); found != changed_counts.end())
                    changed_count = found->second;
                  if (changed_count) {
                    if (first_skipped == kInvalidVid) first_skipped = neighbor;
                    auto& already = first_skipped == neighbor ? first_skipped_count : skipped[neighbor];
                    if (already++ < changed_count) continue;
                  }
                }
                path[depth] = identity;
                labels[r.countPath[depth].from] = hop.to;
                next(hop.to, neighbor);
              }
            }
          };
          if (occurrence == 0) finish_left(from_label, left_vertex);
          else if (occurrence == 1) step_left(0, from_label, left_vertex, finish_left);
          else step_left(1, from_label, left_vertex,
              [&](label_t middle_label, vid_t middle) { step_left(0, middle_label, middle, finish_left); });
        }
      }
    } catch (...) { errors[worker] = std::current_exception(); }
  };
  std::vector<std::jthread> workers;
  for (size_t i = 1; i < workers_count; ++i) workers.emplace_back(run, i);
  run(0);
  for (auto& worker : workers) worker.join();
  for (const auto& error : errors) if (error) std::rethrow_exception(error);
  if (!supported.load()) return fallback();
  if (neug::fill::env(neug::fill::TestHook::FailCarrierDeltaAfterEnum))
    THROW_RUNTIME_ERROR("Injected carrier delta failure after enumeration");
  const auto enumerated = std::chrono::steady_clock::now();
  const int sign = changes.front().kind == EdgeChangeKind::INSERT ? 1 : -1;
  // Keep the carrier-independent two-hop counts current even for endpoint
  // pairs with no carrier edge. Later carrier insertions become lookups;
  // this cache is never rebuilt between ordinary edge-update batches.
  for (const auto& partial : path_partials)
    for (const auto& [key, delta] : partial) {
      auto& count = r.pathCounts[key];
      const __int128 next = __int128(count) + __int128(sign) * delta;
      if (next < 0 || next > std::numeric_limits<int64_t>::max()) THROW_RUNTIME_ERROR("Path COUNT cache is out of range");
      count = int64_t(next);
    }
  size_t capacity = r.countDeltas.size() + (dense ? pair_count : 0);
  if (!dense) for (const auto& local : partial) capacity += local.size();
  r.countDeltas.reserve(capacity);
  const auto source_domain = graph.LidNum(src_label);
  const bool dense_sources = changes.size() >= 1024 && source_domain <= (size_t{1} << 20);
  std::vector<uint8_t> dirty_sources(dense_sources ? source_domain : 0, 0);
  phmap::flat_hash_set<vid_t> sparse_sources;
  auto publish = [&](uint64_t key, __int128 count) {
      auto& destination = r.countDeltas[key];
      const __int128 merged = __int128(destination) + __int128(sign) * count;
      if (merged < std::numeric_limits<int64_t>::min() || merged > std::numeric_limits<int64_t>::max())
        THROW_RUNTIME_ERROR("Carrier delta COUNT merge overflow");
      destination = int64_t(merged);
      if (dense_sources) dirty_sources[vid_t(key >> 32)] = 1;
      else sparse_sources.insert(vid_t(key >> 32));
  };
  if (dense) {
    std::vector<std::vector<std::pair<uint64_t, __int128>>> merged(workers_count);
    auto merge = [&](size_t partition) {
    try {
    for (size_t word = words * partition / workers_count;
         word < words * (partition + 1) / workers_count; ++word) {
      uint64_t active = 0;
      for (size_t worker = 0; worker < workers_count; ++worker) {
        auto& bits = touched[worker * words + word];
        active |= bits;
        bits = 0;
      }
      while (active) {
        const auto index = word * 64 + __builtin_ctzll(active);
        active &= active - 1;
        __int128 total = 0;
        for (size_t worker = 0; worker < workers_count; ++worker) {
          auto& value = dense_values[worker * pair_count + index];
          total += value;
          value = 0;
        }
        merged[partition].emplace_back(r.carrierKeyOrder[index], total);
      }
    }
    } catch (...) { errors[partition] = std::current_exception(); }
    };
    workers.clear();
    for (size_t worker = 1; worker < workers_count; ++worker) workers.emplace_back(merge, worker);
    merge(0);
    for (auto& worker : workers) worker.join();
    for (const auto& error : errors) if (error) std::rethrow_exception(error);
    lease.dirty = false;
    for (const auto& partition : merged)
      for (const auto& [key, total] : partition) publish(key, total);
  } else for (const auto& local : partial)
    for (const auto& [key, count] : local) publish(key, count);
  if (!r.secondaryColumn.empty())
    for (const auto& local : secondary_partials)
      for (const auto& [key, count] : local) {
        auto& destination = r.secondaryCountDeltas[key];
        const __int128 merged = __int128(destination) + __int128(sign) * count;
        if (merged < std::numeric_limits<int64_t>::min() ||
            merged > std::numeric_limits<int64_t>::max())
          THROW_RUNTIME_ERROR("Carrier secondary delta merge overflow");
        destination = int64_t(merged);
      }
  auto& affected = r.affected[src_label];
  if (dense_sources) {
    for (size_t source = 0; source < dirty_sources.size(); ++source)
      if (dirty_sources[source]) affected.emplace_hint(affected.end(), source);
  } else for (auto source : sparse_sources) affected.insert(source);
  r.countDeltaReady = true;
  if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "carrier_count_delta", changes.size(), r.countDeltas.size());
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "CarrierDeltaCollect target=" << target_name_ << " events=" << changes.size()
              << " pairs=" << r.countDeltas.size()
              << " prepare_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(prepared - started).count()
              << " enumerate_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(enumerated - prepared).count()
              << " merge_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - enumerated).count();
  return true;
}

bool PatternMaterializedIndex::RefreshCarrierPathCounts(
    PropertyGraph& graph, timestamp_t ts, Allocator& alloc,
    UpdateTransaction* txn, size_t& evaluated_rows) {
  auto& r = *source_runtime_;
  if (r.countPath.empty() ||
      neug::fill::env(neug::fill::Flag::DisableCarrierPathCount))
    return false;
  const auto started = std::chrono::steady_clock::now();
  const auto [source_label, destination_label] = r.pairs.front();
  const bool independent_carrier_path = r.carrierPairsOnly &&
      std::none_of(r.countPath.begin(), r.countPath.end(), [&](const auto& step) {
        return std::any_of(r.hopTables[step.relation].begin(),
                           r.hopTables[step.relation].end(),
                           [&](const auto& table) { return table.edge_label == r.target; });
      });
  // A carrier-only DELETE does not change the counted path. If every changed
  // endpoint pair lost its last physical carrier, no surviving edge needs a
  // property update. Keep this shortcut away from paths that use the carrier
  // relation themselves.
  if (independent_carrier_path && !r.changedCarrierSlots.empty() &&
      std::all_of(r.changedCarrierSlots.begin(), r.changedCarrierSlots.end(),
                  [&](size_t slot) { return r.carrierPairs[slot].first < 0; })) {
    evaluated_rows = 0;
    if (!mirror_consumer_.expired()) r.mirrorPublished = true;
    return true;
  }
  // Repeated endpoint probes duplicate the same path expansion when many
  // changed carriers share a source. In that case one grouped traversal per
  // source is cheaper. Cached two-hop counts remain constant-time probes.
  const bool use_carrier_pairs = r.carrierPairsOnly &&
      (r.pathCountsReady || r.changedCarrierSlots.size() <=
          std::max<size_t>(4096, 2 * r.affected[source_label].size()));
  if (use_carrier_pairs) {
    for (auto source : r.affected[source_label])
      if (r.parallelCarrierSources.contains(source)) r.unsafeKeys.insert({source_label, source});
    // A carrier mutation only changes its endpoint pair. Retain the cached
    // physical slots and initialize/recount that pair, instead of rescanning
    // every carrier and path belonging to the affected source vertex.
    const auto& slots = r.changedCarrierSlots;
    std::vector<uint64_t> keys;
    keys.reserve(slots.size());
    for (auto slot : slots) keys.push_back(r.carrierKeyOrder[slot]);
    std::vector<int64_t> units(keys.size(), 0);
    std::vector<int64_t> secondary_units(
        r.secondaryColumn.empty() ? 0 : keys.size(), 0);
    std::vector<std::vector<SourceRuntime::Hop>> forward, backward;
    for (const auto& step : r.countPath) forward.push_back(r.pathHops(step, false, graph, ts, pattern_ir_));
    for (auto step = r.countPath.rbegin(); step != r.countPath.rend(); ++step)
      backward.push_back(r.pathHops(*step, true, graph, ts, pattern_ir_));
    const auto worker_count = std::max<size_t>(1, std::min<size_t>(max_maintenance_workers_,
                                                              (keys.size() + 511) / 512));
    std::atomic<bool> supported{true};
    std::vector<std::exception_ptr> errors(worker_count);
    auto run = [&](size_t worker) {
      try {
        using Edge = std::tuple<label_t, label_t, label_t, vid_t, vid_t>;
        std::array<Edge, 3> path;
        std::array<label_t, 4> labels{};
        auto degree = [](const auto& hops, label_t label, vid_t vertex) {
          size_t count = 0;
          for (const auto& hop : hops) if (hop.from == label) {
            const auto edges = hop.view.get_edges(vertex);
            if (edges.start_ptr && edges.cfg.stride > 0)
              count += (static_cast<const char*>(edges.end_ptr) -
                        static_cast<const char*>(edges.start_ptr)) / edges.cfg.stride;
          }
          return count;
        };
        for (size_t i = keys.size() * worker / worker_count;
             i < keys.size() * (worker + 1) / worker_count; ++i) {
          const auto key = keys[i];
          if (r.carrierPairs[slots[i]].first < 0) continue;
          if (r.pathCountsReady && r.secondaryColumn.empty()) {
            const auto found = r.pathCounts.find(key);
            units[i] = found == r.pathCounts.end() ? 0 : found->second;
            continue;
          }
          const auto source = vid_t(key >> 32), destination = vid_t(key);
          const bool reverse = degree(backward.front(), destination_label, destination) <
                               degree(forward.front(), source_label, source);
          const auto& hops = reverse ? backward : forward;
          const auto end_label = reverse ? source_label : destination_label;
          const auto end_vertex = reverse ? source : destination;
          labels[r.anchor] = source_label;
          labels[r.countDestination] = destination_label;
          auto walk = [&](auto&& self, size_t depth, label_t label, vid_t vertex) -> void {
            if (depth == hops.size()) {
              if (label == end_label && vertex == end_vertex) {
                const auto value = r.contribution(labels);
                if (units[i] > r.maxUnits() - value) THROW_RUNTIME_ERROR("Carrier path aggregate overflow");
                units[i] += value;
                if (!r.secondaryColumn.empty()) {
                  const auto weight = r.secondaryContribution(labels);
                  if (secondary_units[i] > std::numeric_limits<int64_t>::max() - weight)
                    THROW_RUNTIME_ERROR("Carrier secondary aggregate overflow");
                  secondary_units[i] += weight;
                }
              }
              return;
            }
            const auto& step = r.countPath[reverse ? r.countPath.size() - 1 - depth : depth];
            for (const auto& hop : hops[depth]) {
              if (hop.from != label || (depth + 1 == hops.size() && hop.to != end_label)) continue;
              for (auto neighbor : hop.view.get_edges(vertex)) {
                if (depth + 1 == hops.size() && neighbor != end_vertex) continue;
                const Edge identity = hop.outgoing
                    ? Edge{hop.edge, hop.from, hop.to, vertex, neighbor}
                    : Edge{hop.edge, hop.to, hop.from, neighbor, vertex};
                for (size_t previous = 0; previous < depth; ++previous)
                  if (path[previous] == identity) { supported.store(false); return; }
                path[depth] = identity;
                labels[reverse ? step.from : step.to] = hop.to;
                self(self, depth + 1, hop.to, neighbor);
              }
            }
          };
          walk(walk, 0, reverse ? destination_label : source_label, reverse ? destination : source);
        }
      } catch (...) { errors[worker] = std::current_exception(); }
    };
    std::vector<std::jthread> workers;
    for (size_t worker = 1; worker < worker_count; ++worker) workers.emplace_back(run, worker);
    run(0);
    for (auto& worker : workers) worker.join();
    for (const auto& error : errors) if (error) std::rethrow_exception(error);
    if (!supported.load()) return false;
    const auto carriers = graph.GetGenericOutgoingGraphView(source_label, destination_label, r.target, ts);
    const auto schema = graph.schema().get_edge_schema(source_label, destination_label, r.target);
    using Updates = std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>;
    struct Column { int property; bool rows; EdgeDataAccessor accessor; Updates updates; };
    std::vector<Column> columns;
    for (const auto& name : r.columns)
      columns.push_back({schema->get_property_index(name), name == row_count_column_,
          graph.GetEdgeDataAccessor(source_label, destination_label, r.target, name), {}});
    std::vector<std::vector<Updates>> staged(worker_count, std::vector<Updates>(columns.size()));
    auto prepare = [&](size_t worker) {
      try {
        for (size_t i = keys.size() * worker / worker_count;
             i < keys.size() * (worker + 1) / worker_count; ++i) {
          const auto& pair = r.carrierPairs[slots[i]];
          if (pair.first < 0) continue;
          const auto source = vid_t(keys[i] >> 32), destination = vid_t(keys[i]);
          const auto multiplicity = int64_t(1 + pair.parallel.size());
          const auto adjacent = carriers.get_edges(source);
          auto stage = [&](int32_t offset) {
            if (!adjacent.start_ptr || adjacent.cfg.stride <= 0 || offset < 0 ||
                size_t(offset) >= size_t((static_cast<const char*>(adjacent.end_ptr) -
                                         static_cast<const char*>(adjacent.start_ptr)) / adjacent.cfg.stride))
              THROW_RUNTIME_ERROR("Carrier pair physical slot is out of range");
            NbrIterator edge;
            edge.init(static_cast<const char*>(adjacent.start_ptr) + size_t(offset) * adjacent.cfg.stride,
                      adjacent.end_ptr, adjacent.cfg, adjacent.timestamp, adjacent.start_ptr);
            if (edge == adjacent.end() || edge.get_vertex() != destination)
              THROW_RUNTIME_ERROR("Carrier pair physical slot changed during maintenance");
            for (size_t column = 0; column < columns.size(); ++column) {
              const auto& info = columns[column];
              const auto value = info.rows
                  ? r.pathValue(units[i], multiplicity, true)
                  : r.columns[column] == r.secondaryColumn
                      ? r.pathValue(secondary_units[i], multiplicity, false)
                      : r.pathValue(units[i], multiplicity, false);
              if (info.accessor.get_data(edge) != value)
                staged[worker][column].emplace_back(source, destination, offset, value);
            }
          };
          stage(pair.first);
          for (auto offset : pair.parallel) stage(offset);
        }
      } catch (...) { errors[worker] = std::current_exception(); }
    };
    workers.clear();
    for (size_t worker = 1; worker < worker_count; ++worker) workers.emplace_back(prepare, worker);
    prepare(0);
    for (auto& worker : workers) worker.join();
    for (const auto& error : errors) if (error) std::rethrow_exception(error);
    StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
    for (size_t column = 0; column < columns.size(); ++column) {
      auto& info = columns[column];
      for (auto& worker : staged)
        info.updates.insert(info.updates.end(), std::make_move_iterator(worker[column].begin()),
                            std::make_move_iterator(worker[column].end()));
      if (txn) {
        if (!txn->UpdateEdgePropertyBatch(source_label, destination_label, r.target, info.property,
                                           info.updates, max_maintenance_workers_))
          THROW_RUNTIME_ERROR("Carrier pair batch write failed");
      } else for (const auto& [source, destination, offset, value] : info.updates)
        writer.UpdateEdgeProperty(source_label, source, destination_label, destination, r.target, offset, -1, info.property, value);
    }
    if (!mirror_consumer_.expired()) {
      for (const auto& info : columns)
        (info.rows ? r.mirrorPresenceUpdates : r.mirrorValueUpdates) = info.updates;
      r.mirrorPublished = true;
    }
    evaluated_rows = keys.size();
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "CarrierPairProfile target=" << target_name_ << " pairs=" << keys.size()
                << " total_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                    std::chrono::steady_clock::now() - started).count();
    return true;
  }
  if (r.countDeltaReady && txn) {
    struct Column {
      int property;
      bool row_count;
      EdgeDataAccessor accessor;
      std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates;
    };
    std::vector<Column> columns;
    size_t value_column = 0;
    size_t secondary_column = 0;
    for (const auto& name : r.columns) {
      if (name != row_count_column_ && name != r.secondaryColumn)
        value_column = columns.size();
      if (name == r.secondaryColumn) secondary_column = columns.size();
      columns.push_back({graph.schema().get_edge_schema(source_label, destination_label, r.target)
                            ->get_property_index(name), name == row_count_column_,
                        graph.GetEdgeDataAccessor(source_label, destination_label, r.target, name), {}});
      columns.back().updates.reserve(r.countDeltas.size());
    }
    const auto carriers = graph.GetGenericOutgoingGraphView(source_label, destination_label, r.target, ts);
    for (auto source : r.affected[source_label])
      if (r.parallelCarrierSources.contains(source)) r.unsafeKeys.insert({source_label, source});
    const std::vector<std::pair<uint64_t, int64_t>> work(r.countDeltas.begin(), r.countDeltas.end());
    const auto workers_count = std::max<size_t>(1, std::min<size_t>(max_maintenance_workers_,
                                                       (work.size() + 4095) / 4096));
    using Updates = std::vector<std::tuple<vid_t, vid_t, int32_t, Property>>;
    std::vector<std::vector<Updates>> staged(workers_count, std::vector<Updates>(columns.size()));
    std::vector<std::exception_ptr> errors(workers_count);
    auto prepare = [&](size_t worker) {
    try {
    for (auto& column : staged[worker]) column.reserve(work.size() / workers_count + 1);
    for (size_t i = work.size() * worker / workers_count;
         i < work.size() * (worker + 1) / workers_count; ++i) {
      const auto [key, delta] = work[i];
      const auto secondary_delta = r.secondaryColumn.empty() ? int64_t{0} :
          (r.secondaryCountDeltas.contains(key) ? r.secondaryCountDeltas.at(key) : int64_t{0});
      if (!delta && !secondary_delta) continue;
      const auto source = vid_t(key >> 32), destination = vid_t(key);
      const auto& pair = r.carrierPairs.at(r.carrierPairKeys.at(key));
      const auto multiplicity = int64_t(1 + pair.parallel.size());
      const auto adjacent = carriers.get_edges(source);
      auto update = [&](int32_t offset) {
        if (!adjacent.start_ptr || adjacent.cfg.stride <= 0 || offset < 0 ||
            size_t(offset) >= size_t((static_cast<const char*>(adjacent.end_ptr) -
                                     static_cast<const char*>(adjacent.start_ptr)) / adjacent.cfg.stride))
          THROW_RUNTIME_ERROR("Carrier path cached physical slot is out of range");
        NbrIterator edge;
        edge.init(static_cast<const char*>(adjacent.start_ptr) + size_t(offset) * adjacent.cfg.stride,
                   adjacent.end_ptr, adjacent.cfg, adjacent.timestamp, adjacent.start_ptr);
        if (edge == adjacent.end() || edge.get_offset() != offset || edge.get_vertex() != destination)
          THROW_RUNTIME_ERROR("Carrier path cached physical slot changed during maintenance");
        const __int128 count = __int128(r.storedUnits(columns[value_column].accessor.get_data(edge))) +
                               __int128(delta) * (r.carrierAfterAggregate ? 1 : multiplicity);
        if (count < 0 || count > r.maxUnits())
          THROW_RUNTIME_ERROR("Carrier path delta COUNT is out of range");
        if (r.carrierAfterAggregate && count && multiplicity > 1)
          THROW_RUNTIME_ERROR("REL FILL requires one source row per endpoint key");
        __int128 secondary_count = 0;
        if (!r.secondaryColumn.empty()) {
          secondary_count = __int128(columns[secondary_column].accessor.get_data(edge).as_int64()) +
                            __int128(secondary_delta) * multiplicity;
          if (secondary_count < 0 || secondary_count > count)
            THROW_RUNTIME_ERROR("Carrier secondary COUNT is out of range");
        }
        for (size_t i = 0; i < columns.size(); ++i) {
          const auto& column = columns[i];
          const auto value = column.row_count
              ? Property::from_int64(count ? (r.carrierAfterAggregate ? multiplicity : 1) : 0)
              : i == secondary_column && !r.secondaryColumn.empty()
                  ? Property::from_int64(int64_t(secondary_count))
              : r.pathValue(count, 1, false);
          if (column.accessor.get_data(edge) != value)
            staged[worker][i].emplace_back(source, destination, offset, value);
        }
      };
      update(pair.first);
      for (auto offset : pair.parallel) update(offset);
    }
    } catch (...) { errors[worker] = std::current_exception(); }
    };
    std::vector<std::jthread> workers;
    for (size_t worker = 1; worker < workers_count; ++worker) workers.emplace_back(prepare, worker);
    prepare(0);
    for (auto& worker : workers) worker.join();
    for (const auto& error : errors) if (error) std::rethrow_exception(error);
    for (size_t column = 0; column < columns.size(); ++column)
      for (auto& worker : staged)
        columns[column].updates.insert(columns[column].updates.end(),
            std::make_move_iterator(worker[column].begin()), std::make_move_iterator(worker[column].end()));
    const auto prepared = std::chrono::steady_clock::now();
    for (const auto& column : columns)
      if (!txn->UpdateEdgePropertyBatch(source_label, destination_label, r.target,
                                        column.property, column.updates, max_maintenance_workers_))
        THROW_RUNTIME_ERROR("Carrier path delta batch write failed");
    if (!mirror_consumer_.expired()) {
      for (const auto& column : columns)
        (column.row_count ? r.mirrorPresenceUpdates : r.mirrorValueUpdates) = column.updates;
      r.mirrorPublished = true;
    }
    evaluated_rows = r.countDeltas.size();
    r.countDeltaReady = false;
    r.countDeltas.clear();
    r.secondaryCountDeltas.clear();
    if (FillMaintenanceProfileEnabled())
      LOG(INFO) << "CarrierCountDeltaProfile target=" << target_name_ << " pairs=" << evaluated_rows
                << " prepare_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(prepared - started).count()
                << " batch_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - prepared).count()
                << " write_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                    std::chrono::steady_clock::now() - started).count();
    return true;
  }
  // Bound scratch memory for the per-worker dense destination lookup.
  if (graph.LidNum(destination_label) > (size_t{1} << 20)) return false;
  std::vector<std::vector<SourceRuntime::Hop>> hops(r.countPath.size());
  for (size_t i = 0; i < r.countPath.size(); ++i)
    hops[i] = r.pathHops(r.countPath[i], false, graph, ts, pattern_ir_);
  const auto carriers = graph.GetGenericOutgoingGraphView(
      source_label, destination_label, r.target, ts);
  struct Count { int64_t paths = 0, secondary = 0, multiplicity = 0; };
  struct Source {
    vid_t vertex;
    std::vector<std::pair<vid_t, Count>> counts;
    size_t weight = 0;
  };
  std::vector<Source> sources;
  for (auto vertex : r.affected[source_label])
    if (graph.IsValidLid(source_label, vertex, ts)) sources.push_back({vertex, {}});
  for (auto& source : sources)
    for (const auto& hop : hops.front())
      if (hop.from == source_label) {
        const auto edges = hop.view.get_edges(source.vertex);
        if (edges.start_ptr && edges.cfg.stride > 0)
          source.weight += (static_cast<const char*>(edges.end_ptr) -
                            static_cast<const char*>(edges.start_ptr)) / edges.cfg.stride;
      }
  std::sort(sources.begin(), sources.end(), [](const auto& a, const auto& b) {
    return a.weight > b.weight;
  });
  std::atomic<bool> supported{true};
  std::atomic<size_t> next{0};
  std::exception_ptr error;
  std::mutex error_mutex;
  auto worker = [&]() {
    try {
      using Edge = std::tuple<label_t, label_t, label_t, vid_t, vid_t>;
      std::array<Edge, 3> path;
      const auto absent = std::numeric_limits<size_t>::max();
      std::array<label_t, 4> labels{};
      labels[r.anchor] = source_label;
      std::vector<size_t> positions(graph.LidNum(destination_label), absent);
      std::vector<vid_t> touched;
      for (;;) {
        const auto begin = next.fetch_add(1, std::memory_order_relaxed);
        if (begin >= sources.size()) break;
        for (size_t index = begin; index < std::min(begin + 1, sources.size()); ++index) {
          auto& source = sources[index];
          for (auto destination : touched) positions[destination] = absent;
          touched.clear();
          const auto adjacent = carriers.get_edges(source.vertex);
          source.counts.reserve(count_visible_neighbors(adjacent));
          for (auto destination : adjacent) {
            if (positions[destination] == absent) {
              positions[destination] = source.counts.size();
              source.counts.emplace_back(destination, Count{});
              touched.push_back(destination);
            }
            ++source.counts[positions[destination]].second.multiplicity;
          }
          if (source.counts.empty()) continue;
          auto walk = [&](auto&& self, size_t depth, label_t label, vid_t vertex) -> void {
            if (depth == hops.size()) {
              if (label == destination_label && positions[vertex] != absent) {
                auto& count = source.counts[positions[vertex]].second;
                const auto contribution = r.contribution(labels);
                if (count.paths > r.maxUnits() - contribution)
                  THROW_RUNTIME_ERROR("Carrier path COUNT overflow");
                count.paths += contribution;
                if (!r.secondaryColumn.empty()) {
                  const auto weight = r.secondaryContribution(labels);
                  if (count.secondary > std::numeric_limits<int64_t>::max() - weight)
                    THROW_RUNTIME_ERROR("Carrier secondary COUNT overflow");
                  count.secondary += weight;
                }
              }
              return;
            }
            for (const auto& hop : hops[depth]) {
              if (hop.from != label) continue;
              for (auto neighbor : hop.view.get_edges(vertex)) {
                const Edge identity = hop.outgoing
                    ? Edge{hop.edge, hop.from, hop.to, vertex, neighbor}
                    : Edge{hop.edge, hop.to, hop.from, neighbor, vertex};
                // Reusing an endpoint pair of the same relationship table can
                // require physical TRAIL identity checks. Leave those rare
                // cyclic cases to the original source pipeline.
                for (size_t previous = 0; previous < depth; ++previous)
                  if (path[previous] == identity) {
                    supported.store(false, std::memory_order_relaxed);
                    return;
                  }
                path[depth] = identity;
                labels[r.countPath[depth].to] = hop.to;
                self(self, depth + 1, hop.to, neighbor);
              }
            }
          };
          walk(walk, 0, source_label, source.vertex);
          for (const auto& [destination, count] : source.counts)
            if (count.paths && count.multiplicity > std::numeric_limits<int64_t>::max() / count.paths)
              THROW_RUNTIME_ERROR("Carrier path COUNT overflow");
        }
      }
    } catch (...) {
      std::lock_guard<std::mutex> guard(error_mutex);
      if (!error) error = std::current_exception();
    }
  };
  const auto worker_count = std::min<size_t>(std::max<size_t>(1, max_maintenance_workers_),
                                            std::max<size_t>(1, sources.size() / 128));
  std::vector<std::thread> workers;
  for (size_t i = 1; i < worker_count; ++i) workers.emplace_back(worker);
  worker();
  for (auto& thread : workers) thread.join();
  if (error) std::rethrow_exception(error);
  if (!supported.load()) return false;
  const auto counted = std::chrono::steady_clock::now();
  size_t writes = 0;
  struct Column {
    int property;
    bool row_count;
    EdgeDataAccessor accessor;
    std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates;
  };
  std::vector<Column> columns;
  for (const auto& name : r.columns)
    columns.push_back({graph.schema().get_edge_schema(source_label, destination_label, r.target)
                          ->get_property_index(name), name == row_count_column_,
                      graph.GetEdgeDataAccessor(source_label, destination_label, r.target, name), {}});
  StorageAPUpdateInterface writer(graph, ts, alloc, fill_registry_);
  std::vector<size_t> positions(graph.LidNum(destination_label));
  for (const auto& source : sources) {
    for (size_t i = 0; i < source.counts.size(); ++i) positions[source.counts[i].first] = i;
    for (const auto& [destination, count] : source.counts) {
      evaluated_rows += count.paths != 0;
      if (count.multiplicity > 1) r.unsafeKeys.insert({source_label, source.vertex});
    }
    const auto adjacent = carriers.get_edges(source.vertex);
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
      const auto& count = source.counts.at(positions[edge.get_vertex()]).second;
      for (auto& column : columns) {
        const auto value = column.row_count
            ? r.pathValue(count.paths, count.multiplicity, true)
            : r.columns[&column - columns.data()] == r.secondaryColumn
                ? r.pathValue(count.secondary, count.multiplicity, false)
                : r.pathValue(count.paths, count.multiplicity, false);
        if (column.accessor.get_data(edge) == value) continue;
        ++writes;
        if (txn) {
          column.updates.emplace_back(source.vertex, edge.get_vertex(), edge.get_offset(), value);
        } else {
          writer.UpdateEdgeProperty(source_label, source.vertex, destination_label,
              edge.get_vertex(), r.target, edge.get_offset(), -1, column.property, value);
        }
      }
    }
  }
  if (txn)
    for (const auto& column : columns)
      if (!txn->UpdateEdgePropertyBatch(source_label, destination_label, r.target,
                                        column.property, column.updates, max_maintenance_workers_))
        THROW_RUNTIME_ERROR("Carrier path count batch write failed");
  if (!mirror_consumer_.expired() && txn) {
    for (const auto& column : columns)
      (column.row_count ? r.mirrorPresenceUpdates : r.mirrorValueUpdates) = column.updates;
    r.mirrorPublished = true;
  }
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "CarrierCountProfile target=" << target_name_ << " sources=" << sources.size()
              << " workers=" << worker_count << " writes=" << writes
              << " count_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(counted - started).count()
              << " write_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() - counted).count();
  if (fill_registry_) fill_registry_->RecordMaintenancePath(target_name_, "carrier_count_recompute", 0, evaluated_rows);
  return true;
}

bool PatternMaterializedIndex::InitializeReplyTreeCount(PropertyGraph& graph,
                                                        timestamp_t ts) {
  auto& state = *source_runtime_->replyTreeCount;
  state.ready = false;
  state.pending.clear();
  const auto comments = graph.LidNum(state.comment);
  const auto posts = graph.LidNum(state.post);
  state.parents.assign(comments, {});
  state.roots.assign(comments, kInvalidVid);
  state.rootAllowed.assign(posts, 0);
  state.commentEligible.assign(comments, 0);
  state.postEligible.assign(posts, 0);
  graph.GetVertexSet(state.post, ts).foreach_vertex([&](vid_t post) {
    state.rootAllowed[post] = state.allowedRoot(graph, post);
    state.postEligible[post] = state.eligible(graph, state.post, post);
  });
  const auto commentParents = graph.GetGenericOutgoingGraphView(
      state.comment, state.comment, state.reply, ts);
  const auto postParents = graph.GetGenericOutgoingGraphView(
      state.comment, state.post, state.reply, ts);
  bool unique = true;
  graph.GetVertexSet(state.comment, ts).foreach_vertex([&](vid_t child) {
    state.commentEligible[child] = state.eligible(graph, state.comment, child);
    size_t count = 0;
    for (auto parent : commentParents.get_edges(child)) {
      if (++count == 1) state.parents[child] = {state.comment, parent};
    }
    for (auto parent : postParents.get_edges(child)) {
      if (++count == 1) state.parents[child] = {state.post, parent};
    }
    if (count > 1) unique = false;
  });
  if (!unique) return false;
  std::vector<uint8_t> visit(comments, 0);
  std::vector<vid_t> path;
  for (vid_t start = 0; start < comments; ++start) {
    if (!graph.IsValidLid(state.comment, start, ts) || visit[start] == 2) continue;
    path.clear();
    vid_t at = start, root = kInvalidVid;
    while (true) {
      if (at >= comments || !graph.IsValidLid(state.comment, at, ts)) return false;
      if (visit[at] == 2) { root = state.roots[at]; break; }
      if (visit[at] == 1) return false;  // A reachable COMMENT cycle is not a tree.
      visit[at] = 1;
      path.push_back(at);
      const auto parent = state.parents[at];
      if (parent.vertex == kInvalidVid) break;
      if (parent.label == state.post) {
        if (parent.vertex >= posts || !graph.IsValidLid(state.post, parent.vertex, ts)) return false;
        root = parent.vertex;
        break;
      }
      at = parent.vertex;
    }
    for (auto child : path) { state.roots[child] = root; visit[child] = 2; }
  }
  state.ready = true;
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "ReplyTreeCountCache target=" << target_name_
              << " comments=" << comments << " posts=" << posts;
  return true;
}

bool PatternMaterializedIndex::RefreshReplyTreeCount(PropertyGraph& graph,
                                                     timestamp_t ts,
                                                     UpdateTransaction* txn) {
  auto& r = *source_runtime_;
  auto& tree = *r.replyTreeCount;
  if (!tree.ready || tree.pending.empty()) return false;
  const bool profile = FillMaintenanceProfileEnabled();
  const auto started = std::chrono::steady_clock::now();
  const auto events = tree.pending.size();
  size_t touchedMessages = 0;
  auto fallback = [&] {
    tree.rememberAffected(graph, ts, tree.pending, r.affected[tree.person]);
    tree.ready = false;
    tree.pending.clear();
    return false;
  };
  auto injectFailure = [&] {
    if (!neug::fill::env(neug::fill::TestHook::FailSourceRefresh))
      return;
    const auto* target =
        neug::fill::env(neug::fill::TestHook::FailSourceRefreshTarget);
    if (!target || target_name_ == target)
      THROW_RUNTIME_ERROR("Injected source refresh failure after reply tree writes");
  };
  auto write = [&](int property, const std::vector<std::pair<vid_t, Property>>& values) {
    if (values.empty()) return;
    if (txn) {
      if (!txn->UpdateVertexPropertyBatch(tree.person, property, values,
                                          values.size() < 16384 ? 1 : max_maintenance_workers_))
        THROW_RUNTIME_ERROR("Reply tree COUNT write failed");
    } else for (const auto& [person, value] : values)
      graph.UpdateVertexProperty(tree.person, person, property, value, ts);
  };
  const bool replyBatch = tree.pending.front().identity.edgeLabel == tree.reply;
  if (!std::all_of(tree.pending.begin(), tree.pending.end(), [&](const auto& event) {
        return (event.identity.edgeLabel == tree.reply) == replyBatch &&
               event.kind == tree.pending.front().kind;
      })) return fallback();
  phmap::flat_hash_map<vid_t, __int128> deltas;
  std::vector<SourceRuntime::ReplyTreeCount::Parent> parents;
  std::vector<vid_t> changed;
  if (replyBatch) {
    parents = tree.parents;
    changed.reserve(tree.pending.size());
    for (const auto& event : tree.pending) {
      const auto& edge = event.identity;
      if (edge.src >= parents.size()) return fallback();
      auto& parent = parents[edge.src];
      if (event.kind == EdgeChangeKind::DELETE) {
        if (parent.label != edge.dstLabel || parent.vertex != edge.dst) return fallback();
        parent = {};
      } else {
        if (parent.vertex != kInvalidVid) return fallback();
        parent = {edge.dstLabel, edge.dst};
      }
      changed.push_back(edge.src);
    }
    // Verify the complete poststate at each changed child. This also catches
    // parallel physical edges, even when an event batch was incomplete.
    const auto commentParents = graph.GetGenericOutgoingGraphView(
        tree.comment, tree.comment, tree.reply, ts);
    const auto postParents = graph.GetGenericOutgoingGraphView(
        tree.comment, tree.post, tree.reply, ts);
    for (auto child : changed) {
      size_t count = 0;
      SourceRuntime::ReplyTreeCount::Parent actual;
      for (auto parent : commentParents.get_edges(child)) {
        ++count; actual = {tree.comment, parent};
      }
      for (auto parent : postParents.get_edges(child)) {
        ++count; actual = {tree.post, parent};
      }
      if (count > 1 || actual.vertex != parents[child].vertex ||
          (count && actual.label != parents[child].label)) return fallback();
    }
    // A changed child carries its entire COMMENT descendant subtree. If a
    // descendant edge was removed in this batch, its child is another seed.
    std::vector<uint8_t> visited(parents.size(), 0);
    std::vector<vid_t> affected;
    affected.reserve(changed.size());
    auto add = [&](vid_t child) {
      if (child >= visited.size()) return false;
      if (!visited[child]) { visited[child] = 1; affected.push_back(child); }
      return true;
    };
    for (auto child : changed) if (!add(child)) return fallback();
    const auto children = graph.GetGenericIncomingGraphView(
        tree.comment, tree.comment, tree.reply, ts);
    for (size_t at = 0; at < affected.size(); ++at)
      for (auto child : children.get_edges(affected[at]))
        if (!add(child)) return fallback();
    touchedMessages = affected.size();
    // A functional parent graph may still contain a COMMENT cycle. Chase
    // each affected node with local cycle detection before changing a cache.
    phmap::flat_hash_map<vid_t, vid_t> resolved;
    resolved.reserve(affected.size());
    std::vector<uint32_t> chaseMarks(parents.size(), 0);
    uint32_t chase = 0;
    std::vector<vid_t> path;
    auto rootOf = [&](vid_t start) -> std::optional<vid_t> {
      ++chase;
      path.clear();
      vid_t at = start, root = kInvalidVid;
      while (true) {
        if (at >= parents.size() || chaseMarks[at] == chase) return std::nullopt;
        chaseMarks[at] = chase;
        if (auto found = resolved.find(at); found != resolved.end()) {
          root = found->second; break;
        }
        path.push_back(at);
        const auto parent = parents[at];
        if (parent.vertex == kInvalidVid) break;
        if (parent.label == tree.post) {
          if (parent.vertex >= tree.rootAllowed.size()) return std::nullopt;
          root = parent.vertex; break;
        }
        if (parent.label != tree.comment) return std::nullopt;
        at = parent.vertex;
      }
      for (auto vertex : path) resolved.try_emplace(vertex, root);
      return root;
    };
    const auto authors = graph.GetGenericOutgoingGraphView(
        tree.comment, tree.person, tree.creator, ts);
    for (auto child : affected) {
      const auto next = rootOf(child);
      if (!next) return fallback();
      const auto old = tree.roots[child];
      const bool oldMatch = old != kInvalidVid && tree.rootAllowed[old];
      const bool newMatch = *next != kInvalidVid && tree.rootAllowed[*next];
      if (oldMatch == newMatch || !tree.commentEligible[child]) continue;
      const int sign = newMatch ? 1 : -1;
      for (auto author : authors.get_edges(child)) deltas[author] += sign;
    }
    // Apply cache changes only after every proof check and transactional
    // materialized write has succeeded.
    changed = std::move(affected);
    std::vector<vid_t> nextRoots;
    nextRoots.reserve(changed.size());
    for (auto child : changed) nextRoots.push_back(*rootOf(child));
    auto publish = [&] {
      for (size_t i = 0; i < changed.size(); ++i) tree.roots[changed[i]] = nextRoots[i];
      tree.parents.swap(parents);
    };
    // Publish only after the target writes have succeeded.
    std::vector<std::pair<vid_t, Property>> values, presence;
    const auto column = graph.GetVertexPropertyColumn(tree.person, tree.countProperty);
    const auto present = tree.presenceProperty >= 0
        ? graph.GetVertexPropertyColumn(tree.person, tree.presenceProperty) : nullptr;
    for (const auto& [person, delta] : deltas) {
      if (!delta) continue;
      const auto old = column->get_prop(person);
      const __int128 before = old.type() == DataTypeId::kEmpty ? 0 : old.as_int64();
      const __int128 after = before + delta;
      if (after < 0 || after > std::numeric_limits<int64_t>::max())
        THROW_RUNTIME_ERROR("Reply tree COUNT out of range");
      values.emplace_back(person, Property::from_int64(static_cast<int64_t>(after)));
      if (present && (before == 0) != (after == 0))
        presence.emplace_back(person, Property::from_int64(after != 0));
    }
    write(tree.countProperty, values);
    if (!presence.empty()) write(tree.presenceProperty, presence);
    injectFailure();
    publish();
  } else {
    for (const auto& event : tree.pending) {
      const auto& edge = event.identity;
      const bool comment = edge.srcLabel == tree.comment;
      const vid_t root = comment ? tree.roots.at(edge.src) : edge.src;
      const bool eligible = comment ? tree.commentEligible.at(edge.src)
                                    : tree.postEligible.at(edge.src);
      if (eligible && root != kInvalidVid && tree.rootAllowed.at(root))
        deltas[edge.dst] += event.kind == EdgeChangeKind::INSERT ? 1 : -1;
    }
    std::vector<std::pair<vid_t, Property>> values, presence;
    const auto column = graph.GetVertexPropertyColumn(tree.person, tree.countProperty);
    const auto present = tree.presenceProperty >= 0
        ? graph.GetVertexPropertyColumn(tree.person, tree.presenceProperty) : nullptr;
    for (const auto& [person, delta] : deltas) {
      if (!delta) continue;
      const auto old = column->get_prop(person);
      const __int128 before = old.type() == DataTypeId::kEmpty ? 0 : old.as_int64();
      const __int128 after = before + delta;
      if (after < 0 || after > std::numeric_limits<int64_t>::max())
        THROW_RUNTIME_ERROR("Reply tree COUNT out of range");
      values.emplace_back(person, Property::from_int64(static_cast<int64_t>(after)));
      if (present && (before == 0) != (after == 0))
        presence.emplace_back(person, Property::from_int64(after != 0));
    }
    write(tree.countProperty, values);
    if (!presence.empty()) write(tree.presenceProperty, presence);
    injectFailure();
  }
  if (fill_registry_) fill_registry_->RecordSourceScope(target_name_, false,
      deltas.size(), deltas.size());
  if (fill_registry_) fill_registry_->RecordMaintenancePath(
      target_name_, "reply_tree_count", events, deltas.size());
  if (profile)
    LOG(INFO) << "ReplyTreeCountProfile target=" << target_name_
              << " events=" << events << " reply=" << replyBatch
              << " messages=" << touchedMessages << " persons=" << deltas.size()
              << " total_ns=" << std::chrono::duration_cast<std::chrono::nanoseconds>(
                     std::chrono::steady_clock::now() - started).count();
  tree.pending.clear();
  r.affected.clear();
  r.dirty = false;
  r.rewriteState->store(true);
  return true;
}

}  // namespace neug
