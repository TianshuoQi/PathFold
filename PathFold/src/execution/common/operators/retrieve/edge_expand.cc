/** Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "neug/execution/common/operators/retrieve/edge_expand.h"

#include <cstring>
#include <map>
#include <unordered_map>

#include "neug/execution/common/edge_identity.h"
#include "neug/utils/encoder.h"
#include "parallel_hashmap/phmap.h"

#include "neug/execution/common/columns/value_columns.h"
#include "neug/execution/common/operators/retrieve/edge_expand_impl.h"
#include "neug/execution/expression/predicates.h"
#include "neug/execution/utils/opr_timer.h"
#include "neug/storages/graph/graph_interface.h"

namespace neug {

namespace execution {

struct CanonicalEdgeIdentityResolver::Impl {
  struct IncomingPosition {
    vid_t source;
    std::string payload;
    size_t rank;
  };
  // [merge] (A) fixed-width keys instead of encoded payload strings.
  enum class Mode { GENERIC, ROW_ID, FIXED };
  struct FastKey {
    vid_t vertex;
    uint64_t timestamp;
    uint64_t value;
    bool operator==(const FastKey& other) const {
      return vertex == other.vertex && timestamp == other.timestamp &&
             value == other.value;
    }
  };
  struct FastKeyHash {
    size_t operator()(const FastKey& key) const {
      uint64_t h = key.value * 0x9e3779b97f4a7c15ULL;
      h ^= key.timestamp + 0x7f4a7c159e3779b9ULL + (h << 6) + (h >> 2);
      h ^= static_cast<uint64_t>(key.vertex) + (h << 6) + (h >> 2);
      return static_cast<size_t>(h ^ (h >> 31));
    }
  };
  struct FastIncoming {
    vid_t source;
    FastKey key;
    uint32_t rank;
  };
  struct Table {
    bool unbundled = false;
    bool timestamps = false;
    Mode mode = Mode::GENERIC;
    std::vector<EdgeDataAccessor> properties;
    phmap::flat_hash_map<vid_t, phmap::flat_hash_map<size_t, int32_t>> rowOutgoing;
    phmap::flat_hash_map<vid_t, phmap::flat_hash_map<int32_t, FastIncoming>> fastIncoming;
    phmap::flat_hash_map<vid_t, phmap::flat_hash_map<FastKey, std::vector<int32_t>, FastKeyHash>>
        fastOutgoing;
    std::map<vid_t, std::unordered_map<int32_t, IncomingPosition>> incoming;
    std::map<vid_t, std::unordered_map<std::string, std::vector<int32_t>>> outgoing;
  };
  std::map<LabelTriplet, Table> tables;
  std::map<std::pair<LabelTriplet, vid_t>,
           std::map<std::pair<vid_t, int32_t>, int32_t>> incoming_offsets;

  static std::string payload(const Table& table, const NbrIterator& edge) {
    std::vector<char> bytes;
    Encoder encoder(bytes);
    if (table.unbundled) {
      // Both CSR entries reference the same immutable property-row identity.
      // Their timestamps can differ after a property update.
      encoder.put_long(*static_cast<const size_t*>(edge.get_data_ptr()));
    } else {
      // Bundled tables store independent copies. Match equal occurrences by
      // visible timestamp/payload and rank, as transactional offset resolution
      // does; never identify a parallel edge by payload value alone.
      // Immutable CSRs have no timestamp field. In mixed-direction storage,
      // omit timestamps on both sides so the two representations still match.
      if (table.timestamps) encoder.put_long(edge.get_timestamp());
      for (const auto& accessor : table.properties) {
        auto value = property_to_value(accessor.get_data(edge));
        encoder.put_byte(value.IsNull() ? 0 : 1);
        if (!value.IsNull()) encode_value(value, encoder);
      }
    }
    return std::string(bytes.begin(), bytes.end());
  }

  static bool fixedWidth(DataTypeId type) {
    switch (type) {
    case DataTypeId::kBoolean: case DataTypeId::kInt32: case DataTypeId::kUInt32:
    case DataTypeId::kInt64: case DataTypeId::kUInt64: case DataTypeId::kFloat:
    case DataTypeId::kDouble: case DataTypeId::kDate: case DataTypeId::kTimestampMs:
      return true;
    default:
      return false;
    }
  }

  static uint64_t bits(const Property& value) {
    switch (value.type()) {
    case DataTypeId::kEmpty: return 0;
    case DataTypeId::kBoolean: return value.as_bool() ? 1 : 0;
    case DataTypeId::kInt32: return static_cast<uint32_t>(value.as_int32());
    case DataTypeId::kUInt32: return value.as_uint32();
    case DataTypeId::kInt64: return static_cast<uint64_t>(value.as_int64());
    case DataTypeId::kUInt64: return value.as_uint64();
    case DataTypeId::kFloat: {
      const float f = value.as_float();
      uint32_t raw;
      std::memcpy(&raw, &f, sizeof(raw));
      return raw;
    }
    case DataTypeId::kDouble: {
      const double d = value.as_double();
      uint64_t raw;
      std::memcpy(&raw, &d, sizeof(raw));
      return raw;
    }
    case DataTypeId::kDate: return value.as_date().to_u32();
    case DataTypeId::kTimestampMs: return static_cast<uint64_t>(value.as_datetime().milli_second);
    default:
      THROW_RUNTIME_ERROR("Unexpected edge payload type for fixed-width identity");
    }
  }

  static FastKey fastKey(const Table& table, vid_t vertex, const NbrIterator& edge) {
    return FastKey{vertex,
                   table.timestamps ? static_cast<uint64_t>(edge.get_timestamp()) : 0,
                   table.properties.empty() ? 0 : bits(table.properties[0].get_data(edge))};
  }

  static std::string key(vid_t endpoint, const std::string& payload) {
    std::vector<char> bytes;
    Encoder encoder(bytes);
    encoder.put_int(endpoint);
    bytes.insert(bytes.end(), payload.begin(), payload.end());
    return std::string(bytes.begin(), bytes.end());
  }
};

namespace {
thread_local bool elide_incoming_identity = false;
}  // namespace

ScopedIncomingEdgeIdentityElision::ScopedIncomingEdgeIdentityElision(bool enable)
    : previous_(elide_incoming_identity) {
  elide_incoming_identity = enable;
}
ScopedIncomingEdgeIdentityElision::~ScopedIncomingEdgeIdentityElision() {
  elide_incoming_identity = previous_;
}
bool ScopedIncomingEdgeIdentityElision::active() { return elide_incoming_identity; }

CanonicalEdgeIdentityResolver::CanonicalEdgeIdentityResolver(
    const StorageReadInterface& graph) : graph_(graph) {}
CanonicalEdgeIdentityResolver::~CanonicalEdgeIdentityResolver() = default;

int32_t CanonicalEdgeIdentityResolver::outgoing_offset(
    const LabelTriplet& label, vid_t src, vid_t dst, Direction direction,
    const NbrIterator& edge) {
  if (direction == Direction::kOut) return edge.get_offset();
  if (elide_incoming_identity) return -1;
  if (!impl_) impl_ = std::make_unique<Impl>();
  auto [table_it, new_table] = impl_->tables.try_emplace(label);
  auto& table = table_it->second;
  if (new_table) {
    const auto schema = graph_.schema().get_edge_schema(
        label.src_label, label.dst_label, label.edge_label);
    table.timestamps = schema->oe_mutable && schema->ie_mutable;
    const auto& types = graph_.schema().get_edge_properties(
        label.src_label, label.dst_label, label.edge_label);
    for (size_t i = 0; i < types.size(); ++i) {
      if (types[i].id() == DataTypeId::kEmpty) continue;
      auto accessor = graph_.GetEdgeDataAccessor(
          label.src_label, label.dst_label, label.edge_label, i);
      table.unbundled = !accessor.is_bundled();
      table.properties.push_back(std::move(accessor));
    }
    bool fixed = table.properties.size() <= 1;
    for (const auto& type : types)
      if (type.id() != DataTypeId::kEmpty && !Impl::fixedWidth(type.id())) fixed = false;
    table.mode = table.unbundled ? Impl::Mode::ROW_ID
               : fixed ? Impl::Mode::FIXED : Impl::Mode::GENERIC;
  }
  if (table.mode == Impl::Mode::ROW_ID) {
    // Both CSR entries reference the same immutable property row.
    const auto row = *static_cast<const size_t*>(edge.get_data_ptr());
    auto [rows_it, new_rows] = table.rowOutgoing.try_emplace(src);
    if (new_rows) {
      const auto adjacent = graph_.GetGenericOutgoingGraphView(
          label.src_label, label.dst_label, label.edge_label).get_edges(src);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
        rows_it->second.emplace(*static_cast<const size_t*>(it.get_data_ptr()),
                                it.get_offset());
    }
    const auto found = rows_it->second.find(row);
    if (found == rows_it->second.end())
      THROW_RUNTIME_ERROR("Cannot resolve matching outgoing relationship identity");
    return found->second;
  }
  if (table.mode == Impl::Mode::FIXED) {
    auto [in_it, new_in] = table.fastIncoming.try_emplace(dst);
    if (new_in) {
      phmap::flat_hash_map<Impl::FastKey, uint32_t, Impl::FastKeyHash> ranks;
      const auto adjacent = graph_.GetGenericIncomingGraphView(
          label.dst_label, label.src_label, label.edge_label).get_edges(dst);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        const auto key = Impl::fastKey(table, it.get_vertex(), it);
        in_it->second.emplace(it.get_offset(),
                              Impl::FastIncoming{it.get_vertex(), key, ranks[key]++});
      }
    }
    const auto position = in_it->second.find(edge.get_offset());
    if (position == in_it->second.end() || position->second.source != src)
      THROW_RUNTIME_ERROR("Cannot resolve visible incoming relationship identity");
    auto [out_it, new_out] = table.fastOutgoing.try_emplace(src);
    if (new_out) {
      const auto adjacent = graph_.GetGenericOutgoingGraphView(
          label.src_label, label.dst_label, label.edge_label).get_edges(src);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
        out_it->second[Impl::fastKey(table, it.get_vertex(), it)].push_back(it.get_offset());
    }
    auto wanted = position->second.key;
    wanted.vertex = dst;
    const auto matching = out_it->second.find(wanted);
    if (matching == out_it->second.end() || position->second.rank >= matching->second.size())
      THROW_RUNTIME_ERROR("Cannot resolve matching outgoing relationship identity");
    return matching->second[position->second.rank];
  }
  auto [incoming_it, new_incoming] = table.incoming.try_emplace(dst);
  if (new_incoming) {
    std::unordered_map<std::string, size_t> ranks;
    const auto adjacent = graph_.GetGenericIncomingGraphView(
        label.dst_label, label.src_label, label.edge_label).get_edges(dst);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      auto payload = Impl::payload(table, it);
      const auto group = Impl::key(it.get_vertex(), payload);
      const size_t rank = ranks[group]++;
      incoming_it->second.emplace(it.get_offset(),
          Impl::IncomingPosition{it.get_vertex(), std::move(payload), rank});
    }
  }
  const auto position = incoming_it->second.find(edge.get_offset());
  if (position == incoming_it->second.end() || position->second.source != src)
    THROW_RUNTIME_ERROR("Cannot resolve visible incoming relationship identity");
  auto [outgoing_it, new_outgoing] = table.outgoing.try_emplace(src);
  if (new_outgoing) {
    const auto adjacent = graph_.GetGenericOutgoingGraphView(
        label.src_label, label.dst_label, label.edge_label).get_edges(src);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it)
      outgoing_it->second[Impl::key(it.get_vertex(), Impl::payload(table, it))]
          .push_back(it.get_offset());
  }
  const auto matching = outgoing_it->second.find(
      Impl::key(dst, position->second.payload));
  if (matching == outgoing_it->second.end() ||
      position->second.rank >= matching->second.size())
    THROW_RUNTIME_ERROR("Cannot resolve matching outgoing relationship identity");
  return matching->second[position->second.rank];
}

void CanonicalEdgeIdentityResolver::complete_offsets(EdgeRecord& edge) {
  // A mutation target always needs both physical locations.
  ScopedIncomingEdgeIdentityElision resolve(false);
  const auto& label = edge.label;
  if (edge.oe_offset < 0) {
    const bool incoming = edge.dir == Direction::kIn;
    const auto adjacent = incoming
        ? graph_.GetGenericIncomingGraphView(label.dst_label, label.src_label,
                                            label.edge_label).get_edges(edge.dst)
        : graph_.GetGenericOutgoingGraphView(label.src_label, label.dst_label,
                                            label.edge_label).get_edges(edge.src);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      if (it.get_vertex() != (incoming ? edge.src : edge.dst)) continue;
      if (incoming && edge.ie_offset >= 0
              ? it.get_offset() != edge.ie_offset
              : it.get_data_ptr() != edge.prop)
        continue;
      edge.oe_offset = outgoing_offset(label, edge.src, edge.dst, edge.dir, it);
      if (incoming) edge.ie_offset = it.get_offset();
      break;
    }
    if (edge.oe_offset < 0)
      THROW_RUNTIME_ERROR("Cannot resolve bound relationship physical identity");
  }
  if (edge.ie_offset >= 0) return;
  if (!impl_) impl_ = std::make_unique<Impl>();
  auto [positions, inserted] = impl_->incoming_offsets.try_emplace(
      std::make_pair(label, edge.dst));
  if (inserted) {
    const auto adjacent = graph_.GetGenericIncomingGraphView(
        label.dst_label, label.src_label, label.edge_label).get_edges(edge.dst);
    for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
      const auto canonical = outgoing_offset(label, it.get_vertex(), edge.dst,
                                            Direction::kIn, it);
      positions->second.emplace(std::make_pair(it.get_vertex(), canonical),
                                it.get_offset());
    }
  }
  const auto position = positions->second.find({edge.src, edge.oe_offset});
  if (position == positions->second.end())
    THROW_RUNTIME_ERROR("Cannot resolve bound relationship incoming identity");
  edge.ie_offset = position->second;
}

Context EdgeExpand::remove_null_from_ctx(Context&& ctx, int tag_id) {
  std::shared_ptr<IVertexColumn> vertex_col =
      std::dynamic_pointer_cast<IVertexColumn>(ctx.get(tag_id));
  std::vector<size_t> selected_offsets;
  size_t num = vertex_col->size();
  for (size_t k = 0; k < num; ++k) {
    if (vertex_col->has_value(k)) {
      selected_offsets.push_back(k);
    }
  }
  ctx.reshuffle(selected_offsets);
  return ctx;
}

neug::result<Context> EdgeExpand::expand_degree(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params) {
  auto vertex_col =
      dynamic_cast<const IVertexColumn*>(ctx.get(params.v_tag).get());

  std::unordered_map<label_t, std::vector<GenericView>> mps;
  const auto& vertex_labels = vertex_col->get_labels_set();
  for (auto label : params.labels) {
    if (params.dir == Direction::kOut || params.dir == Direction::kBoth) {
      if (vertex_labels.find(label.src_label) != vertex_labels.end()) {
        mps[label.src_label].emplace_back(graph.GetGenericOutgoingGraphView(
            label.src_label, label.dst_label, label.edge_label));
      }
    }
    if (params.dir == Direction::kIn || params.dir == Direction::kBoth) {
      if (vertex_labels.find(label.dst_label) != vertex_labels.end()) {
        mps[label.dst_label].emplace_back(graph.GetGenericIncomingGraphView(
            label.dst_label, label.src_label, label.edge_label));
      }
    }
  }
  ValueColumnBuilder<int64_t> builder;
  std::vector<size_t> shuffle_offset;
  if (mps.empty()) {
    ctx.set_with_reshuffle(params.alias, builder.finish(), shuffle_offset);
    return ctx;
  }
  foreach_vertex(*vertex_col, [&](size_t index, label_t label, vid_t v) {
    int64_t degree = 0;
    if (mps.count(label)) {
      for (auto& view : mps.at(label)) {
        auto es = view.get_edges(v);
        for (auto it = es.begin(); it != es.end(); ++it) {
          ++degree;
        }
      }
    }

    if ((!params.is_optional) && degree == 0) {
      return;
    }
    builder.push_back_opt(degree);
    shuffle_offset.push_back(index);
  });
  ctx.set_with_reshuffle(params.alias, builder.finish(), shuffle_offset);
  return ctx;
}

template <typename CMP_T>
static neug::result<Context> expand_edge_with_special_edge_predicate_impl1(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params, const SpecialPredicateConfig& config,
    const CMP_T& cmp_value) {
  auto input_col =
      std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.v_tag));
  if (input_col->is_optional() || params.is_optional) {
    LOG(ERROR) << "not support optional edge expand with predicate";
    RETURN_UNSUPPORTED_ERROR("not support optional edge expand");
  }
  auto input_vertex_labels_set = input_col->get_labels_set();
  std::vector<LabelTriplet> expected_labels;
  for (const auto& triplet : params.labels) {
    if ((params.dir == Direction::kOut || params.dir == Direction::kBoth) &&
        input_vertex_labels_set.count(triplet.src_label)) {
      expected_labels.emplace_back(triplet);
    } else if ((params.dir == Direction::kIn ||
                params.dir == Direction::kBoth) &&
               input_vertex_labels_set.count(triplet.dst_label)) {
      expected_labels.emplace_back(triplet);
    }
  }
  {
    std::sort(expected_labels.begin(), expected_labels.end());
    expected_labels.erase(
        std::unique(expected_labels.begin(), expected_labels.end()),
        expected_labels.end());
  }
  if (expected_labels.empty()) {
    MLVertexColumnBuilder builder;
    auto col = builder.finish();
    ctx.set_with_reshuffle(params.alias, col, {});
    return ctx;
  } else if (expected_labels.size() == 1) {
    SLEdgePropertyGetter<typename CMP_T::data_t> accessor(
        graph, expected_labels, config.property_name);
    EdgePropertyCmpPredicate<typename CMP_T::data_t,
                             SLEdgePropertyGetter<typename CMP_T::data_t>,
                             CMP_T>
        pred(accessor, cmp_value);
    return EdgeExpand::expand_edge(graph, std::move(ctx), params, pred);
  } else {
    MLEdgePropertyGetter<typename CMP_T::data_t> accessor(
        graph, expected_labels, config.property_name);
    EdgePropertyCmpPredicate<typename CMP_T::data_t,
                             MLEdgePropertyGetter<typename CMP_T::data_t>,
                             CMP_T>
        pred(accessor, cmp_value);
    return EdgeExpand::expand_edge(graph, std::move(ctx), params, pred);
  }
}

template <typename T>
static neug::result<Context> expand_edge_with_special_edge_predicate_impl0(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params, const SpecialPredicateConfig& config,
    const Value& target_val) {
  T target = [&target_val]() -> T {
    if constexpr (std::is_same_v<T, std::string_view>) {
      return StringValue::Get(target_val);
    } else {
      return target_val.template GetValue<T>();
    }
  }();
  if (config.ptype == SPPredicateType::kPropertyGT) {
    GTCmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  } else if (config.ptype == SPPredicateType::kPropertyLT) {
    LTCmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  } else if (config.ptype == SPPredicateType::kPropertyEQ) {
    EQCmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  } else if (config.ptype == SPPredicateType::kPropertyNE) {
    NECmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  } else if (config.ptype == SPPredicateType::kPropertyLE) {
    LECmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  } else {
    CHECK(config.ptype == SPPredicateType::kPropertyGE);
    GECmp<T> target_cmp(target);
    return expand_edge_with_special_edge_predicate_impl1(
        graph, std::move(ctx), params, config, target_cmp);
  }
}

neug::result<Context> EdgeExpand::expand_edge_with_special_edge_predicate(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params, const SpecialPredicateConfig& config,
    const Value& target_val) {
  if (config.param_type == DataTypeId::kInt32) {
    return expand_edge_with_special_edge_predicate_impl0<int>(
        graph, std::move(ctx), params, config, target_val);
  } else if (config.param_type == DataTypeId::kInt64) {
    return expand_edge_with_special_edge_predicate_impl0<int64_t>(
        graph, std::move(ctx), params, config, target_val);
  } else if (config.param_type == DataTypeId::kTimestampMs) {
    return expand_edge_with_special_edge_predicate_impl0<DateTime>(
        graph, std::move(ctx), params, config, target_val);
  } else if (config.param_type == DataTypeId::kVarchar) {
    return expand_edge_with_special_edge_predicate_impl0<std::string_view>(
        graph, std::move(ctx), params, config, target_val);
  } else {
    LOG(ERROR) << "not support edge property type "
               << DataType(config.param_type).ToString();
    RETURN_UNSUPPORTED_ERROR("not support edge property type " +
                             DataType(config.param_type).ToString());
  }
}

template <typename T>
void expand_vertex_ep_cmp_impl(const StorageReadInterface& graph,
                               const SLVertexColumn& input_column,
                               MSVertexColumnBuilder& builder,
                               std::vector<size_t>& offsets,
                               label_t input_label, label_t nbr_label,
                               label_t edge_label, Direction dir,
                               const Value& cmp_value, SPPredicateType tp) {
  T cmp_val = [&cmp_value]() -> T {
    if constexpr (std::is_same_v<T, std::string_view>) {
      return StringValue::Get(cmp_value);
    } else {
      return cmp_value.template GetValue<T>();
    }
  }();

  auto view = (dir == Direction::kOut)
                  ? graph.GetGenericOutgoingGraphView(input_label, nbr_label,
                                                      edge_label)
                  : graph.GetGenericIncomingGraphView(input_label, nbr_label,
                                                      edge_label);
  auto& vertices = input_column.vertices();
  size_t vertex_num = vertices.size();
  auto ed_accessor = graph.GetEdgeDataAccessor(
      dir == Direction::kOut ? input_label : nbr_label,
      dir == Direction::kOut ? nbr_label : input_label, edge_label, 0);
  if (view.type() == CsrViewType::kMultipleMutable &&
      ed_accessor.is_bundled()) {
    auto typed_view =
        view.template get_typed_view<T, CsrViewType::kMultipleMutable>();
    if (tp == SPPredicateType::kPropertyGT) {
      for (size_t idx = 0; idx < vertex_num; ++idx) {
        vid_t v = vertices[idx];
        typed_view.foreach_nbr_gt(v, cmp_val, [&](vid_t nbr, const T& ed) {
          builder.push_back_opt(nbr);
          offsets.push_back(idx);
        });
      }
    } else {
      CHECK(tp == SPPredicateType::kPropertyLT);
      for (size_t idx = 0; idx < vertex_num; ++idx) {
        vid_t v = vertices[idx];
        typed_view.foreach_nbr_lt(v, cmp_val, [&](vid_t nbr, const T& ed) {
          builder.push_back_opt(nbr);
          offsets.push_back(idx);
        });
      }
    }
  } else {
    if (tp == SPPredicateType::kPropertyGT) {
      for (size_t idx = 0; idx < vertex_num; ++idx) {
        vid_t v = vertices[idx];
        auto es = view.get_edges(v);
        for (auto it = es.begin(); it != es.end(); ++it) {
          auto nbr = it.get_vertex();
          auto ed = ed_accessor.get_typed_data<T>(it);
          if (cmp_val < ed) {
            builder.push_back_opt(nbr);
            offsets.push_back(idx);
          }
        }
      }
    } else {
      CHECK(tp == SPPredicateType::kPropertyLT);
      for (size_t idx = 0; idx < vertex_num; ++idx) {
        vid_t v = vertices[idx];
        auto es = view.get_edges(v);
        for (auto it = es.begin(); it != es.end(); ++it) {
          auto nbr = it.get_vertex();
          auto ed = ed_accessor.get_typed_data<T>(it);
          if (ed < cmp_val) {
            builder.push_back_opt(nbr);
            offsets.push_back(idx);
          }
        }
      }
    }
  }
}

neug::result<Context> EdgeExpand::expand_vertex_ep_cmp(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params, const Value& ep_val, SPPredicateType tp) {
  if (params.is_optional) {
    LOG(ERROR) << "not support optional edge expand";
    RETURN_UNSUPPORTED_ERROR("not support optional edge expand");
  }
  std::shared_ptr<IVertexColumn> input_vertex_list =
      std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.v_tag));
  VertexColumnType input_vertex_list_type =
      input_vertex_list->vertex_column_type();

  if (input_vertex_list_type == VertexColumnType::kSingle) {
    auto casted_input_vertex_list =
        std::dynamic_pointer_cast<SLVertexColumn>(input_vertex_list);
    label_t input_label = casted_input_vertex_list->label();
    std::vector<std::tuple<label_t, label_t, Direction>> label_dirs;
    for (auto& triplet : params.labels) {
      if (!graph.schema().exist(triplet.src_label, triplet.dst_label,
                                triplet.edge_label)) {
        continue;
      }
      if (triplet.src_label == input_label &&
          ((params.dir == Direction::kOut) ||
           (params.dir == Direction::kBoth))) {
        label_dirs.emplace_back(triplet.dst_label, triplet.edge_label,
                                Direction::kOut);
      }
      if (triplet.dst_label == input_label &&
          ((params.dir == Direction::kIn) ||
           (params.dir == Direction::kBoth))) {
        label_dirs.emplace_back(triplet.src_label, triplet.edge_label,
                                Direction::kIn);
      }
    }

    if (label_dirs.empty()) {
      MLVertexColumnBuilder builder;
      auto col = builder.finish();
      ctx.set_with_reshuffle(params.alias, col, {});
      return ctx;
    }
    {
      std::sort(label_dirs.begin(), label_dirs.end());
      label_dirs.erase(std::unique(label_dirs.begin(), label_dirs.end()),
                       label_dirs.end());
    }
    std::vector<DataTypeId> ed_types;
    for (auto& label_dir : label_dirs) {
      Direction dir = std::get<2>(label_dir);
      label_t nbr_label = std::get<0>(label_dir);
      label_t edge_label = std::get<1>(label_dir);

      auto properties = graph.schema().get_edge_properties(
          dir == Direction::kOut ? input_label : nbr_label,
          dir == Direction::kOut ? nbr_label : input_label, edge_label);

      if (properties.size() != 1) {
        LOG(ERROR) << "not support edge type";
        RETURN_UNSUPPORTED_ERROR("not support edge type");
      }
      auto pt = properties[0].id();
      if (pt != DataTypeId::kTimestampMs && pt != DataTypeId::kInt64 &&
          pt != DataTypeId::kInt32) {
        LOG(ERROR) << "not support edge type";
        RETURN_UNSUPPORTED_ERROR("not support edge type");
      }
      ed_types.push_back(pt);
    }
    MSVertexColumnBuilder builder(std::get<0>(label_dirs[0]));
    std::vector<size_t> offsets;
    size_t ld_idx = 0;
    for (auto& label_dir : label_dirs) {
      label_t nbr_label = std::get<0>(label_dir);
      label_t edge_label = std::get<1>(label_dir);
      Direction dir = std::get<2>(label_dir);
      DataTypeId pt = ed_types[ld_idx++];
      builder.start_label(nbr_label);
      if (pt == DataTypeId::kTimestampMs) {
        expand_vertex_ep_cmp_impl<DateTime>(
            graph, *casted_input_vertex_list, builder, offsets, input_label,
            nbr_label, edge_label, dir, ep_val, tp);
      } else if (pt == DataTypeId::kInt64) {
        expand_vertex_ep_cmp_impl<int64_t>(
            graph, *casted_input_vertex_list, builder, offsets, input_label,
            nbr_label, edge_label, dir, ep_val, tp);
      } else {
        CHECK(pt == DataTypeId::kInt32);
        expand_vertex_ep_cmp_impl<int32_t>(
            graph, *casted_input_vertex_list, builder, offsets, input_label,
            nbr_label, edge_label, dir, ep_val, tp);
      }
    }
    std::shared_ptr<IContextColumn> col = builder.finish();
    ctx.set_with_reshuffle(params.alias, col, offsets);
    return ctx;
  } else {
    LOG(ERROR) << "unexpected to reach here...";
    RETURN_UNSUPPORTED_ERROR("unexpected to reach here...");
  }
}

struct ExpandVertexSPOp {
  template <typename PRED_T>
  static neug::result<Context> eval_with_predicate(
      const PRED_T& pred, const StorageReadInterface& graph, Context&& ctx,
      const EdgeExpandParams& params) {
    return EdgeExpand::expand_vertex<EdgeNbrPredicate<PRED_T>>(
        graph, std::move(ctx), params, EdgeNbrPredicate(pred));
  }
};

neug::result<Context> EdgeExpand::expand_vertex_with_special_vertex_predicate(
    const StorageReadInterface& graph, Context&& ctx,
    const EdgeExpandParams& params, const SpecialPredicateConfig& config,
    const ParamsMap& query_params) {
  auto input_col =
      std::dynamic_pointer_cast<IVertexColumn>(ctx.get(params.v_tag));
  auto input_vertex_labels_set = input_col->get_labels_set();
  std::set<label_t> expected_labels;
  for (const auto& triplet : params.labels) {
    if ((params.dir == Direction::kOut || params.dir == Direction::kBoth) &&
        input_vertex_labels_set.count(triplet.src_label)) {
      expected_labels.insert(triplet.dst_label);
    } else if ((params.dir == Direction::kIn ||
                params.dir == Direction::kBoth) &&
               input_vertex_labels_set.count(triplet.dst_label)) {
      expected_labels.insert(triplet.src_label);
    }
  }
  return dispatch_vertex_predicate<ExpandVertexSPOp>(
      graph, expected_labels, config, query_params, graph, std::move(ctx),
      params);
}

}  // namespace execution

}  // namespace neug
