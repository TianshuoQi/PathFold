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

#include "neug/execution/expression/exprs/pattern_agg_expr.h"
#include <regex>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <limits>
#include <memory>
#include <mutex>
#include <unordered_map>
#include <unordered_set>
#include <utility>

#include "neug/execution/common/types/value.h"
#include "neug/storages/csr/generic_view.h"
#include "neug/storages/graph/schema.h"
#include "neug/utils/exception/exception.h"
#include "neug/utils/property/property.h"

namespace neug {
namespace execution {
namespace {

constexpr int32_t kNoProp = -1;
// Vertex primary keys live in the oid index rather than a property column.
constexpr int32_t kPrimaryKeyProp = -2;

class Scanner {
 public:
  explicit Scanner(const std::string& text) : text_(text) {}

  bool eof() const { return pos_ >= text_.size(); }
  char cur() const { return text_[pos_]; }

  void skip_space() {
    while (!eof() && std::isspace(static_cast<unsigned char>(text_[pos_]))) {
      ++pos_;
    }
  }

  bool at(char candidate) const { return !eof() && cur() == candidate; }

  bool optional(char candidate) {
    skip_space();
    if (at(candidate)) {
      ++pos_;
      return true;
    }
    return false;
  }

  void eat(char expected) {
    skip_space();
    if (!at(expected)) {
      fail(std::string("expected '") + expected + "'");
    }
    ++pos_;
  }

  std::string name() {
    skip_space();
    size_t start = pos_;
    if (eof() || !is_name_start(text_[pos_])) {
      fail("expected a name");
    }
    ++pos_;
    while (!eof() && is_name_char(text_[pos_])) {
      ++pos_;
    }
    return text_.substr(start, pos_ - start);
  }

  std::string literal() {
    skip_space();
    if (eof()) {
      fail("expected a literal");
    }
    char quote = cur();
    if (quote == '\'' || quote == '"') {
      size_t closing = text_.find(quote, pos_ + 1);
      if (closing == std::string::npos) {
        fail("unterminated string literal");
      }
      std::string value = text_.substr(pos_ + 1, closing - pos_ - 1);
      pos_ = closing + 1;
      return quote + value + quote;
    }
    size_t start = pos_;
    while (!eof() &&
           (std::isalnum(static_cast<unsigned char>(text_[pos_])) ||
            text_[pos_] == '.' || text_[pos_] == '_' || text_[pos_] == '-')) {
      ++pos_;
    }
    if (start == pos_) {
      fail("expected a literal");
    }
    return text_.substr(start, pos_ - start);
  }

  [[noreturn]] void fail(const std::string& reason) const {
    THROW_PARSER_EXCEPTION("Malformed WSHORTEST pattern at offset " +
                           std::to_string(pos_) + ": " + reason + " in \"" +
                           text_ + "\"");
  }

 private:
  static bool is_name_start(char c) {
    return std::isalpha(static_cast<unsigned char>(c)) != 0 || c == '_' ||
           c == '$';
  }

  static bool is_name_char(char c) {
    return is_name_start(c) || std::isdigit(static_cast<unsigned char>(c)) != 0;
  }

  const std::string& text_;
  size_t pos_ = 0;
};

bool is_anchor(const std::string& name) { return name == "$s" || name == "$t"; }

std::string trim(const std::string& text) {
  size_t begin = text.find_first_not_of(" \t\n");
  if (begin == std::string::npos) {
    return std::string();
  }
  size_t end = text.find_last_not_of(" \t\n");
  return text.substr(begin, end - begin + 1);
}

void scan_labels(Scanner& scanner, std::vector<std::string>& labels) {
  scanner.skip_space();
  while (scanner.at(':') || scanner.at('|')) {
    scanner.eat(scanner.cur());
    labels.push_back(scanner.name());
    scanner.skip_space();
  }
}

void scan_constraints(Scanner& scanner,
                      std::vector<PatternAggConstraint>& constraints) {
  scanner.skip_space();
  if (!scanner.at('{')) {
    return;
  }
  scanner.eat('{');
  while (true) {
    PatternAggConstraint constraint;
    constraint.property = scanner.name();
    scanner.skip_space();
    if (!scanner.at(':') && !scanner.at('=')) {
      scanner.fail("expected ':' in a property constraint");
    }
    scanner.eat(scanner.cur());
    constraint.literal = scanner.literal();
    constraints.push_back(std::move(constraint));
    scanner.skip_space();
    if (!scanner.optional(',')) {
      break;
    }
  }
  scanner.eat('}');
}

struct ScannedSpec {
  std::string name;
  std::vector<std::string> labels;
  std::vector<PatternAggConstraint> constraints;
};

ScannedSpec scan_spec(Scanner& scanner, char opener, char closer) {
  scanner.eat(opener);
  ScannedSpec spec;
  scanner.skip_space();
  if (!scanner.at(':') && !scanner.at('|') && !scanner.at('{') &&
      !scanner.at(closer)) {
    spec.name = scanner.name();
  }
  scan_labels(scanner, spec.labels);
  scan_constraints(scanner, spec.constraints);
  scanner.eat(closer);
  return spec;
}

// Reads "-[...]->", "<-[...]-" or "-[...]-" and fills in the edge part of the
// hop; the caller reads the vertex that follows.
PatternHopDirection scan_step(Scanner& scanner, PatternAggHop& hop) {
  scanner.skip_space();
  bool left = scanner.optional('<');
  if (!scanner.optional('-')) {
    scanner.fail("expected '-' or '<-' before the edge specification");
  }
  ScannedSpec edge = scan_spec(scanner, '[', ']');
  hop.edge_name = edge.name;
  hop.edge_labels = std::move(edge.labels);
  hop.edge_constraints = std::move(edge.constraints);

  bool right = false;
  if (scanner.optional('-')) {
    right = scanner.optional('>');
  } else {
    scanner.fail("expected '-' after the edge specification");
  }
  if (left && right) {
    scanner.fail("an edge cannot point in both directions");
  }
  if (left) {
    return PatternHopDirection::kIn;
  }
  return right ? PatternHopDirection::kOut : PatternHopDirection::kBoth;
}

// Rewrites a chain written from the $t anchor into the canonical $s-first
// order, so that evaluators only ever walk in one direction.
void canonicalize_chain_order(PatternAggSpec& spec) {
  if (spec.start_at_source) {
    return;
  }
  size_t num_hops = spec.hops.size();
  std::vector<PatternAggHop> reordered(num_hops);
  for (size_t j = 0; j < num_hops; ++j) {
    const PatternAggHop& source = spec.hops[num_hops - 1 - j];
    PatternAggHop& hop = reordered[j];
    if (source.direction == PatternHopDirection::kOut) {
      hop.direction = PatternHopDirection::kIn;
    } else if (source.direction == PatternHopDirection::kIn) {
      hop.direction = PatternHopDirection::kOut;
    } else {
      hop.direction = PatternHopDirection::kBoth;
    }
    hop.edge_name = source.edge_name;
    hop.edge_labels = source.edge_labels;
    hop.edge_constraints = source.edge_constraints;
    // The vertex at the far end of this step was the near end of the step
    // before it; the terminal anchor carries no specification.
    if (j + 1 < num_hops) {
      const PatternAggHop& ahead = spec.hops[num_hops - 2 - j];
      hop.vertex_name = ahead.vertex_name;
      hop.vertex_labels = ahead.vertex_labels;
      hop.vertex_constraints = ahead.vertex_constraints;
    }
  }
  spec.hops = std::move(reordered);
  spec.start_at_source = true;
}

PatternAggKind parse_agg_kind(const std::string& text, std::string& var,
                              std::string& property) {
  std::string lowered = trim(text);
  std::transform(lowered.begin(), lowered.end(), lowered.begin(), [](char c) {
    return static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
  });
  size_t open = lowered.find('(');
  if (open == std::string::npos) {
    if (lowered == "count" || lowered == "count(*)") {
      return PatternAggKind::kCount;
    }
    THROW_PARSER_EXCEPTION(
        "The first pattern_agg argument must be count, or one of "
        "SUM/MIN/MAX/AVG over a named variable, but got: " +
        text);
  }
  size_t close = lowered.rfind(')');
  if (close == std::string::npos || close < open) {
    THROW_PARSER_EXCEPTION("Malformed pattern_agg aggregate argument: " + text);
  }
  std::string func = lowered.substr(0, open);
  std::string argument = trim(text.substr(open + 1, close - open - 1));
  size_t dot = argument.find('.');
  if (dot == std::string::npos) {
    THROW_PARSER_EXCEPTION(
        "Expected an aggregate argument of the form <variable>.<property>, "
        "but got: " +
        argument);
  }
  var = trim(argument.substr(0, dot));
  property = trim(argument.substr(dot + 1));
  if (func == "sum") {
    return PatternAggKind::kSum;
  }
  if (func == "min") {
    return PatternAggKind::kMin;
  }
  if (func == "max") {
    return PatternAggKind::kMax;
  }
  if (func == "avg") {
    return PatternAggKind::kAvg;
  }
  THROW_PARSER_EXCEPTION("Unsupported pattern_agg aggregate function: " + func);
}

Value literal_to_value(const std::string& text) {
  if (text.size() >= 2 && (text.front() == '\'' || text.front() == '"') &&
      text.back() == text.front()) {
    return Value::STRING(text.substr(1, text.size() - 2));
  }
  if (text == "true") {
    return Value::BOOLEAN(true);
  }
  if (text == "false") {
    return Value::BOOLEAN(false);
  }
  try {
    if (text.find('.') != std::string::npos) {
      return Value::DOUBLE(std::stod(text));
    }
    return Value::INT64(std::stoll(text));
  } catch (const std::exception&) {
    THROW_PARSER_EXCEPTION("Unsupported pattern_agg literal: " + text);
  }
}

bool is_numeric(const DataType& type) {
  switch (type.id()) {
  case DataTypeId::kInt8:
  case DataTypeId::kInt16:
  case DataTypeId::kInt32:
  case DataTypeId::kInt64:
  case DataTypeId::kUInt8:
  case DataTypeId::kUInt16:
  case DataTypeId::kUInt32:
  case DataTypeId::kUInt64:
  case DataTypeId::kFloat:
  case DataTypeId::kDouble:
    return true;
  default:
    return false;
  }
}

double to_double(const Value& value) {
  if (value.IsNull()) {
    return 0.0;
  }
  if (is_numeric(value.type())) {
    return performCast<double>(value).GetValue<double>();
  }
  THROW_RUNTIME_ERROR("pattern_agg cannot aggregate a non-numeric property");
}

bool constraint_matches(const Value& actual, const Value& expected) {
  if (actual.IsNull()) {
    return false;
  }
  if (is_numeric(actual.type()) && is_numeric(expected.type())) {
    return to_double(actual) == to_double(expected);
  }
  return actual.type().id() == expected.type().id() && actual == expected;
}

struct MemoKey {
  LabelTriplet triplet;
  vid_t src;
  vid_t dst;
  const void* edge_data;

  bool operator==(const MemoKey& other) const {
    return triplet == other.triplet && src == other.src && dst == other.dst &&
           edge_data == other.edge_data;
  }
};

struct MemoKeyHash {
  size_t operator()(const MemoKey& key) const {
    size_t hash = static_cast<size_t>(key.src);
    hash = hash * 0x9E3779B97F4A7C15ull + static_cast<size_t>(key.dst);
    hash ^= static_cast<size_t>(key.triplet.src_label) << 8;
    hash ^= static_cast<size_t>(key.triplet.dst_label) << 16;
    hash ^= static_cast<size_t>(key.triplet.edge_label) << 24;
    hash ^= reinterpret_cast<size_t>(key.edge_data) >> 3;
    return hash;
  }
};

// Resolves one middle pattern against the storage schema and evaluates it for
// the edge Dijkstra is currently relaxing.
class BindedPatternAggExpr final : public EdgeExprBase {
 public:
  BindedPatternAggExpr(const StorageReadInterface& graph,
                       const PatternAggSpec& spec,
                       const Value& lower, const Value& upper)
      : graph_(graph), spec_(spec) {
    if (spec_.branch) {
      window_empty_ = lower.IsNull() || upper.IsNull();
      if (!window_empty_) {
        if (lower.type().id() != DataTypeId::kTimestampMs ||
            upper.type().id() != DataTypeId::kTimestampMs)
          THROW_RUNTIME_ERROR("pattern_agg window bounds must be TIMESTAMP values");
        lower_ms_ = lower.GetValue<timestamp_ms_t>().milli_second;
        upper_ms_ = upper.GetValue<timestamp_ms_t>().milli_second;
        window_empty_ = lower_ms_ > upper_ms_;
      }
    }
    type_ = DataType(DataTypeId::kDouble);
    resolve();
  }

  const DataType& type() const override { return type_; }

  Value eval_edge(const LabelTriplet& triplet, vid_t src, vid_t dst,
                  const void* data_ptr) const override {
    // Count and label-only sums depend on endpoint witnesses, not on the
    // carrier edge or its properties. Enumerate a touched source once per
    // bound expression and group witnesses by destination. This cache lives
    // only for this query; its construction remains inside query timing.
    if (spec_.kind == PatternAggKind::kCount || spec_.label_sum) {
      const MemoKey source_key{triplet, src, 0, nullptr};
      std::shared_ptr<const std::unordered_map<vid_t, double>> values;
      {
        std::lock_guard<std::mutex> guard(memo_mutex_);
        auto found = source_memo_.find(source_key);
        if (found != source_memo_.end()) values = found->second;
      }
      if (!values) {
        std::unordered_map<vid_t, State> grouped;
        // Only retain destinations of this physical carrier. This bounds
        // cache size by touched carrier edges even for high-fanout patterns.
        auto carrier = graph_.GetGenericOutgoingGraphView(
            triplet.src_label, triplet.dst_label, triplet.edge_label);
        auto edges = carrier.get_edges(src);
        for (auto edge = edges.begin(); edge != edges.end(); ++edge)
          grouped.try_emplace(edge.get_vertex());
        std::vector<Frame> frames;
        frames.reserve(hops_.size());
        State unused;
        search(0, triplet.src_label, src, triplet.dst_label, 0,
               frames, unused, &grouped);
        auto computed = std::make_shared<std::unordered_map<vid_t, double>>();
        computed->reserve(grouped.size());
        for (const auto& entry : grouped)
          computed->emplace(entry.first, finalize(entry.second));
        std::lock_guard<std::mutex> guard(memo_mutex_);
        values = source_memo_.emplace(source_key, std::move(computed)).first->second;
      }
      auto found = values->find(dst);
      return Value::DOUBLE(found == values->end() ? 0.0 : found->second);
    }
    MemoKey key{triplet, src, dst, data_ptr};
    {
      std::lock_guard<std::mutex> guard(memo_mutex_);
      auto it = memo_.find(key);
      if (it != memo_.end()) {
        return Value::DOUBLE(it->second);
      }
    }
    double weight = compute(triplet, src, dst);
    {
      std::lock_guard<std::mutex> guard(memo_mutex_);
      memo_.emplace(key, weight);
    }
    return Value::DOUBLE(weight);
  }

 private:
  struct Alt {
    label_t from_label = 0;
    label_t to_label = 0;
    label_t edge_label = 0;
    // false when the step walks against the storage orientation, i.e. the
    // edges of this alternative are incoming for `from_label` vertices.
    bool forward = true;
    std::vector<std::pair<EdgeDataAccessor, Value>> edge_constraints;
    std::vector<std::pair<int32_t, Value>> vertex_constraints;
    bool agg_on_edge = false;
    int32_t agg_prop = kNoProp;
    EdgeDataAccessor agg_accessor;
    bool second_agg_on_edge = false;
    int32_t second_agg_prop = kNoProp;
    EdgeDataAccessor second_agg_accessor;
  };

  struct Hop {
    std::vector<Alt> alts;
    std::vector<std::vector<int32_t>> alts_by_from;
  };

  struct Frame {
    const Alt* alt = nullptr;
    const void* edge_data = nullptr;
    vid_t to_vid = 0;
  };

  struct State {
    int64_t count = 0;
    double sum = 0.0;
    double min = std::numeric_limits<double>::infinity();
    double max = -std::numeric_limits<double>::infinity();
  };

  double compute(const LabelTriplet& triplet, vid_t src, vid_t dst) const {
    std::vector<Frame> frames;
    frames.reserve(spec_.hops.size());
    State state;
    search(0, triplet.src_label, src, triplet.dst_label, dst, frames, state);
    return finalize(state);
  }

  double finalize(const State& state) const {
    switch (spec_.kind) {
    case PatternAggKind::kCount:
      return static_cast<double>(state.count);
    case PatternAggKind::kSum:
      return state.sum;
    case PatternAggKind::kAvg:
      return state.count == 0 ? 0.0
                              : state.sum / static_cast<double>(state.count);
    case PatternAggKind::kMin:
      return state.count == 0 ? 0.0 : state.min;
    case PatternAggKind::kMax:
      return state.count == 0 ? 0.0 : state.max;
    }
    return 0.0;
  }

  void search(size_t depth, label_t from_label, vid_t from_vid,
              label_t end_label, vid_t end_vid, std::vector<Frame>& frames,
              State& state,
              std::unordered_map<vid_t, State>* grouped = nullptr) const {
    if (depth == hops_.size()) {
      if (from_label == end_label && (grouped || from_vid == end_vid)) {
        if (grouped) {
          auto found = grouped->find(from_vid);
          if (found != grouped->end()) accumulate(frames, found->second);
        } else {
          accumulate(frames, state);
        }
      }
      return;
    }
    const Hop& hop = hops_[depth];
    if (from_label >= hop.alts_by_from.size()) {
      return;
    }
    bool terminal = depth + 1 == hops_.size();
    for (int32_t index : hop.alts_by_from[from_label]) {
      const Alt& alt = hop.alts[index];
      if (terminal && alt.to_label != end_label) {
        continue;
      }
      auto view = alt.forward
                      ? graph_.GetGenericOutgoingGraphView(
                            alt.from_label, alt.to_label, alt.edge_label)
                      : graph_.GetGenericIncomingGraphView(
                            alt.from_label, alt.to_label, alt.edge_label);
      auto nbrs = view.get_edges(from_vid);
      for (auto it = nbrs.begin(); it != nbrs.end(); ++it) {
        vid_t to_vid = it.get_vertex();
        if (terminal && !grouped && to_vid != end_vid) {
          continue;
        }
        if (!edge_constraints_ok(alt, it.get_data_ptr()) ||
            !vertex_constraints_ok(alt, to_vid)) {
          continue;
        }
        frames.push_back(Frame{&alt, it.get_data_ptr(), to_vid});
        search(depth + 1, alt.to_label, to_vid, end_label, end_vid, frames,
               state, grouped);
        frames.pop_back();
      }
    }
  }

  bool edge_constraints_ok(const Alt& alt, const void* data_ptr) const {
    for (const auto& constraint : alt.edge_constraints) {
      Value actual =
          property_to_value(constraint.first.get_data_from_ptr(data_ptr));
      if (!constraint_matches(actual, constraint.second)) {
        return false;
      }
    }
    return true;
  }

  bool vertex_constraints_ok(const Alt& alt, vid_t vid) const {
    for (const auto& constraint : alt.vertex_constraints) {
      if (!constraint_matches(
              vertex_property_value(alt.to_label, vid, constraint.first),
              constraint.second)) {
        return false;
      }
    }
    return true;
  }

  Value vertex_property_value(label_t label, vid_t vid, int32_t prop) const {
    if (prop == kPrimaryKeyProp) {
      return property_to_value(graph_.GetVertexId(label, vid));
    }
    return property_to_value(graph_.GetVertexProperty(label, vid, prop));
  }

  void accumulate(const std::vector<Frame>& frames, State& state) const {
    if (spec_.label_sum) {
      bool condition = false;
      for (const auto& [index, name] : label_conditions_)
        condition |= graph_.schema().get_vertex_label_name(
            frames[index].alt->to_label) == name;
      const auto multiplier = spec_.branch
          ? branch_count(frames[branch_anchor_].alt->to_label,
                         frames[branch_anchor_].to_vid) : uint64_t{1};
      state.sum += (condition ? spec_.label_then : spec_.label_else) *
                   static_cast<double>(multiplier);
      return;
    }
    if (spec_.absolute_difference) {
      const auto read = [&](int32_t index, bool second) {
        const auto& frame = frames[static_cast<size_t>(index)];
        if (second) {
          return frame.alt->second_agg_on_edge
              ? property_to_value(frame.alt->second_agg_accessor.get_data_from_ptr(frame.edge_data))
              : vertex_property_value(frame.alt->to_label, frame.to_vid, frame.alt->second_agg_prop);
        }
        return frame.alt->agg_on_edge
            ? property_to_value(frame.alt->agg_accessor.get_data_from_ptr(frame.edge_data))
            : vertex_property_value(frame.alt->to_label, frame.to_vid, frame.alt->agg_prop);
      };
      auto left = read(agg_hop_, false), right = read(second_agg_hop_, true);
      if (left.IsNull() || right.IsNull()) return;
      const double value = std::abs(to_double(left) - to_double(right));
      ++state.count;
      state.min = std::min(state.min, value);
      return;
    }
    ++state.count;
    if (spec_.kind == PatternAggKind::kCount) {
      return;
    }
    const Frame& frame = frames[static_cast<size_t>(agg_hop_)];
    double value =
        frame.alt->agg_on_edge
            ? to_double(property_to_value(
                  frame.alt->agg_accessor.get_data_from_ptr(frame.edge_data)))
            : to_double(vertex_property_value(frame.alt->to_label, frame.to_vid,
                                              frame.alt->agg_prop));
    state.sum += value;
    state.min = std::min(state.min, value);
    state.max = std::max(state.max, value);
  }

  std::vector<label_t> resolve_labels(const std::vector<std::string>& names,
                                      bool vertex) const {
    const Schema& schema = graph_.schema();
    if (names.empty()) {
      return vertex ? schema.get_vertex_label_ids()
                    : schema.get_edge_label_ids();
    }
    std::vector<label_t> labels;
    labels.reserve(names.size());
    for (const std::string& name : names) {
      labels.push_back(vertex ? schema.get_vertex_label_id(name)
                              : schema.get_edge_label_id(name));
    }
    return labels;
  }

  bool bind_edge_constraints(const PatternAggHop& hop, Alt& alt,
                             label_t stored_src, label_t stored_dst) {
    auto edge_schema =
        graph_.schema().get_edge_schema(stored_src, stored_dst, alt.edge_label);
    for (const PatternAggConstraint& constraint : hop.edge_constraints) {
      if (!edge_schema->has_property(constraint.property)) {
        return false;
      }
      alt.edge_constraints.emplace_back(
          graph_.GetEdgeDataAccessor(
              stored_src, stored_dst, alt.edge_label,
              edge_schema->get_property_index(constraint.property)),
          literal_to_value(constraint.literal));
    }
    return true;
  }

  bool bind_vertex_constraints(const PatternAggHop& hop, Alt& alt) {
    if (hop.vertex_constraints.empty()) {
      return true;
    }
    const Schema& schema = graph_.schema();
    auto vertex_schema = schema.get_vertex_schema(alt.to_label);
    for (const PatternAggConstraint& constraint : hop.vertex_constraints) {
      int32_t index = vertex_property_index(schema, *vertex_schema,
                                            alt.to_label, constraint.property);
      if (index < 0) {
        return false;
      }
      alt.vertex_constraints.emplace_back(index,
                                          literal_to_value(constraint.literal));
    }
    return true;
  }

  bool bind_aggregate(Alt& alt, label_t stored_src, label_t stored_dst, bool second = false) {
    const bool on_edge = second ? second_agg_on_edge_ : agg_on_edge_;
    const auto& property = second ? spec_.second_agg_property : spec_.agg_property;
    (second ? alt.second_agg_on_edge : alt.agg_on_edge) = on_edge;
    const Schema& schema = graph_.schema();
    if (on_edge) {
      auto edge_schema =
          schema.get_edge_schema(stored_src, stored_dst, alt.edge_label);
      if (!edge_schema->has_property(property)) {
        return false;
      }
      (second ? alt.second_agg_accessor : alt.agg_accessor) = graph_.GetEdgeDataAccessor(
          stored_src, stored_dst, alt.edge_label,
          edge_schema->get_property_index(property));
      return true;
    }
    auto vertex_schema = schema.get_vertex_schema(alt.to_label);
    auto& prop = second ? alt.second_agg_prop : alt.agg_prop;
    prop = vertex_property_index(schema, *vertex_schema, alt.to_label, property);
    return prop >= 0;
  }

  static int32_t vertex_property_index(const Schema& schema,
                                       const VertexSchema& vertex_schema,
                                       label_t label,
                                       const std::string& property) {
    if (schema.get_vertex_primary_key_name(label) == property) {
      return kPrimaryKeyProp;
    }
    if (!vertex_schema.has_property(property)) {
      return kNoProp;
    }
    return vertex_schema.get_property_index(property);
  }

  void locate_aggregate_variable() {
    if (spec_.kind == PatternAggKind::kCount || spec_.label_sum) {
      return;
    }
    if (is_anchor(spec_.agg_var)) {
      THROW_PARSER_EXCEPTION(
          "pattern_agg cannot aggregate over an anchor property; name the "
          "edge or intermediate vertex to aggregate: " +
          spec_.agg_var);
    }
    for (size_t i = 0; i < spec_.hops.size(); ++i) {
      const PatternAggHop& hop = spec_.hops[i];
      if (!spec_.agg_var.empty() && hop.edge_name == spec_.agg_var) {
        agg_hop_ = static_cast<int32_t>(i);
        agg_on_edge_ = true;
        return;
      }
      if (!spec_.agg_var.empty() && hop.vertex_name == spec_.agg_var) {
        agg_hop_ = static_cast<int32_t>(i);
        agg_on_edge_ = false;
        return;
      }
    }
    THROW_PARSER_EXCEPTION("pattern_agg aggregates " + spec_.agg_var + "." +
                           spec_.agg_property +
                           ", but no such variable appears in the pattern");
  }

  void push_alt(size_t depth, Alt alt) {
    Hop& hop = hops_[depth];
    hop.alts_by_from[alt.from_label].push_back(
        static_cast<int32_t>(hop.alts.size()));
    hop.alts.push_back(std::move(alt));
  }

  Hop resolve_plain_hop(const PatternAggHop& step) {
    Hop result;
    const auto& schema = graph_.schema();
    result.alts_by_from.resize(schema.vertex_label_frontier());
    const auto targets = resolve_labels(step.vertex_labels, true);
    for (auto edge : resolve_labels(step.edge_labels, false)) {
      if (!schema.edge_label_valid(edge)) continue;
      for (auto src : schema.get_vertex_label_ids()) {
        for (auto dst : schema.get_vertex_label_ids()) {
          if (!schema.exist(src, dst, edge)) continue;
          for (bool forward : {true, false}) {
            if ((forward && step.direction == PatternHopDirection::kIn) ||
                (!forward && step.direction == PatternHopDirection::kOut)) continue;
            Alt alt;
            alt.from_label = forward ? src : dst;
            alt.to_label = forward ? dst : src;
            alt.edge_label = edge;
            alt.forward = forward;
            if (!label_in(targets, alt.to_label) ||
                !bind_edge_constraints(step, alt, src, dst) ||
                !bind_vertex_constraints(step, alt)) continue;
            result.alts_by_from[alt.from_label].push_back(result.alts.size());
            result.alts.push_back(std::move(alt));
          }
        }
      }
    }
    return result;
  }

  template <typename F>
  void each_neighbor(const Hop& hop, const VertexRecord& from, F&& visit) const {
    if (from.label_ >= hop.alts_by_from.size()) return;
    for (auto index : hop.alts_by_from[from.label_]) {
      const auto& alt = hop.alts[index];
      auto view = alt.forward
          ? graph_.GetGenericOutgoingGraphView(alt.from_label, alt.to_label, alt.edge_label)
          : graph_.GetGenericIncomingGraphView(alt.from_label, alt.to_label, alt.edge_label);
      const auto edges = view.get_edges(from.vid_);
      for (auto edge = edges.begin(); edge != edges.end(); ++edge) {
        if (edge_constraints_ok(alt, edge.get_data_ptr()) &&
            vertex_constraints_ok(alt, edge.get_vertex()))
          visit(VertexRecord{alt.to_label, edge.get_vertex()});
      }
    }
  }

  uint64_t branch_count(label_t label, vid_t vid) const {
    if (window_empty_) return 0;
    const VertexRecord key{label, vid};
    {
      std::lock_guard<std::mutex> guard(memo_mutex_);
      const auto found = branch_memo_.find(key);
      if (found != branch_memo_.end()) return found->second;
    }
    // Keep every WALK witness, including zero-hop and parallel edges. A
    // branch is a separate MATCH and does not inherit edge-use restrictions
    // from the endpoint chain. Only vertices reached from this touched anchor
    // are inspected; nothing is precomputed over the carrier graph.
    std::vector<VertexRecord> frontier{key}, next;
    uint64_t count = 0;
    const auto& branch = *spec_.branch;
    // Match the native physical [lower, upper) range and its INT32_MAX clamp.
    const uint32_t last = std::min<uint32_t>(branch.hop_upper, INT32_MAX - 1);
    for (uint32_t depth = 0; depth <= last && !frontier.empty(); ++depth) {
      if (depth >= branch.hop_lower) {
        for (const auto& root : frontier) {
          if (!label_in(branch_root_labels_, root.label_)) continue;
          each_neighbor(branch_tail_, root, [&](const VertexRecord& terminal) {
            const auto property = window_properties_.at(terminal.label_);
            if (property < 0) return;
            const auto value = vertex_property_value(terminal.label_, terminal.vid_, property);
            if (value.IsNull()) return;
            const auto time = value.GetValue<timestamp_ms_t>().milli_second;
            if (time >= lower_ms_ && time <= upper_ms_) {
              if (count == std::numeric_limits<uint64_t>::max())
                THROW_RUNTIME_ERROR("pattern_agg branch witness count overflow");
              ++count;
            }
          });
        }
      }
      if (depth == last) break;
      next.clear();
      for (const auto& vertex : frontier)
        each_neighbor(branch_walk_, vertex, [&](const VertexRecord& neighbor) {
          next.push_back(neighbor);
        });
      frontier.swap(next);
    }
    {
      std::lock_guard<std::mutex> guard(memo_mutex_);
      branch_memo_.emplace(key, count);
    }
    return count;
  }

  void resolve_branch() {
    const auto vertex_index = [&](const std::string& name) -> size_t {
      for (size_t i = 0; i < spec_.hops.size(); ++i)
        if (!name.empty() && spec_.hops[i].vertex_name == name) return i;
      THROW_PARSER_EXCEPTION("Unknown intermediate pattern vertex: " + name);
    };
    for (const auto& [variable, label] : spec_.label_conditions)
      label_conditions_.emplace_back(vertex_index(variable), label);
    if (!spec_.branch) return;
    branch_anchor_ = vertex_index(spec_.branch->anchor_var);
    auto walk = spec_.branch->recursive_hop;
    branch_root_labels_ = resolve_labels(walk.vertex_labels, true);
    walk.vertex_labels.clear(); // root labels filter endpoints, not intermediate walks
    branch_walk_ = resolve_plain_hop(walk);
    branch_tail_ = resolve_plain_hop(spec_.branch->tail_hop);
    window_properties_.assign(graph_.schema().vertex_label_frontier(), kNoProp);
    for (const auto& alt : branch_tail_.alts) {
      auto schema = graph_.schema().get_vertex_schema(alt.to_label);
      const auto index = vertex_property_index(graph_.schema(), *schema,
          alt.to_label, spec_.branch->window_property);
      if (index < 0) continue;
      const auto types = graph_.schema().get_vertex_properties(alt.to_label);
      if (static_cast<size_t>(index) >= types.size() ||
          types[index].id() != DataTypeId::kTimestampMs)
        THROW_PARSER_EXCEPTION("pattern_agg window property must be TIMESTAMP");
      window_properties_[alt.to_label] = index;
    }
  }

  void resolve() {
    resolve_branch();
    locate_aggregate_variable();
    if (spec_.absolute_difference) {
      for (size_t i = 0; i < spec_.hops.size(); ++i) {
        const auto& hop = spec_.hops[i];
        if (hop.edge_name == spec_.second_agg_var) {
          second_agg_hop_ = static_cast<int32_t>(i); second_agg_on_edge_ = true; break;
        }
        if (hop.vertex_name == spec_.second_agg_var) {
          second_agg_hop_ = static_cast<int32_t>(i); second_agg_on_edge_ = false; break;
        }
      }
      if (second_agg_hop_ < 0) THROW_PARSER_EXCEPTION("Unknown second aggregate variable: " + spec_.second_agg_var);
    }
    const Schema& schema = graph_.schema();
    std::vector<label_t> vertex_labels = schema.get_vertex_label_ids();
    hops_.resize(spec_.hops.size());
    for (Hop& hop : hops_) {
      hop.alts_by_from.assign(schema.vertex_label_frontier(), {});
    }

    for (size_t depth = 0; depth < spec_.hops.size(); ++depth) {
      const PatternAggHop& step = spec_.hops[depth];
      std::vector<label_t> edge_labels =
          resolve_labels(step.edge_labels, false);
      std::vector<label_t> target_labels =
          resolve_labels(step.vertex_labels, true);
      bool aggregate_here = agg_hop_ == static_cast<int32_t>(depth);
      bool second_aggregate_here = second_agg_hop_ == static_cast<int32_t>(depth);
      bool allow_forward = step.direction != PatternHopDirection::kIn;
      bool allow_backward = step.direction != PatternHopDirection::kOut;

      for (label_t edge_label : edge_labels) {
        if (!schema.edge_label_valid(edge_label)) {
          continue;
        }
        for (label_t stored_src : vertex_labels) {
          for (label_t stored_dst : vertex_labels) {
            if (!schema.exist(stored_src, stored_dst, edge_label)) {
              continue;
            }
            if (allow_forward && label_in(target_labels, stored_dst)) {
              Alt alt;
              alt.from_label = stored_src;
              alt.to_label = stored_dst;
              alt.edge_label = edge_label;
              alt.forward = true;
              if (bind_edge_constraints(step, alt, stored_src, stored_dst) &&
                  bind_vertex_constraints(step, alt) &&
                  (!aggregate_here ||
                   bind_aggregate(alt, stored_src, stored_dst)) &&
                  (!second_aggregate_here || bind_aggregate(alt, stored_src, stored_dst, true))) {
                push_alt(depth, std::move(alt));
              }
            }
            if (allow_backward && label_in(target_labels, stored_src)) {
              Alt alt;
              alt.from_label = stored_dst;
              alt.to_label = stored_src;
              alt.edge_label = edge_label;
              alt.forward = false;
              if (bind_edge_constraints(step, alt, stored_src, stored_dst) &&
                  bind_vertex_constraints(step, alt) &&
                  (!aggregate_here ||
                   bind_aggregate(alt, stored_src, stored_dst)) &&
                  (!second_aggregate_here || bind_aggregate(alt, stored_src, stored_dst, true))) {
                push_alt(depth, std::move(alt));
              }
            }
          }
        }
      }
    }
  }

  static bool label_in(const std::vector<label_t>& labels, label_t label) {
    return labels.empty() ||
           std::find(labels.begin(), labels.end(), label) != labels.end();
  }

  const StorageReadInterface& graph_;
  PatternAggSpec spec_;
  DataType type_;
  std::vector<Hop> hops_;
  int32_t agg_hop_{-1};
  bool agg_on_edge_{false};
  int32_t second_agg_hop_{-1};
  bool second_agg_on_edge_{false};
  // Every execution backend (serial, parallel, procedure) shares one bound
  // expression, so the memo needs its own lock.
  bool window_empty_ = false;
  int64_t lower_ms_ = 0, upper_ms_ = 0;
  size_t branch_anchor_ = 0;
  std::vector<std::pair<size_t, std::string>> label_conditions_;
  Hop branch_walk_, branch_tail_;
  std::vector<label_t> branch_root_labels_;
  std::vector<int32_t> window_properties_;
  mutable std::unordered_map<VertexRecord, uint64_t> branch_memo_;
  mutable std::mutex memo_mutex_;
  mutable std::unordered_map<MemoKey, double, MemoKeyHash> memo_;
  mutable std::unordered_map<
      MemoKey, std::shared_ptr<const std::unordered_map<vid_t, double>>,
      MemoKeyHash> source_memo_;
};

}  // namespace

// The restricted grammar keeps the two MATCH regions explicit. It does not
// flatten the rooted branch into the endpoint chain or silently ignore text.
static std::pair<std::string, std::optional<PatternAggBranch>> split_pattern_branch(
    const std::string& text) {
  static const std::regex matches(R"(^\s*MATCH\s+([\s\S]+?)\s+MATCH\s+([\s\S]+?)\s+WHERE\s+([\s\S]+)$)",
                                  std::regex::icase);
  std::smatch parts;
  if (!std::regex_match(text, parts, matches)) return {text, std::nullopt};
  PatternAggBranch branch;
  std::string branch_text = parts[2];
  static const std::regex range(R"(\*([0-9]+)\.\.([0-9]*))");
  std::smatch bounds;
  if (!std::regex_search(branch_text, bounds, range))
    THROW_PARSER_EXCEPTION("A rooted pattern branch requires an explicit WALK range");
  const auto first_edge_open = branch_text.find('[');
  const auto first_edge_close = branch_text.find(']');
  if (first_edge_open == std::string::npos || first_edge_close == std::string::npos ||
      static_cast<size_t>(bounds.position()) < first_edge_open ||
      static_cast<size_t>(bounds.position()) > first_edge_close)
    THROW_PARSER_EXCEPTION("Only the first rooted-branch hop may be recursive");
  const auto lower = std::stoull(bounds[1]);
  const auto upper = bounds[2].length() ? std::stoull(bounds[2]) : uint64_t{UINT32_MAX};
  if (lower > upper || upper > UINT32_MAX)
    THROW_PARSER_EXCEPTION("Invalid rooted pattern WALK bounds");
  branch.hop_lower = static_cast<uint32_t>(lower);
  branch.hop_upper = static_cast<uint32_t>(upper);
  branch_text.erase(static_cast<size_t>(bounds.position()), static_cast<size_t>(bounds.length()));
  Scanner scanner(branch_text);
  auto anchor = scan_spec(scanner, '(', ')');
  if (anchor.name.empty() || is_anchor(anchor.name) || !anchor.labels.empty() ||
      !anchor.constraints.empty())
    scanner.fail("branch must start at an unconstrained named intermediate vertex");
  branch.anchor_var = anchor.name;
  branch.recursive_hop.direction = scan_step(scanner, branch.recursive_hop);
  auto root = scan_spec(scanner, '(', ')');
  if (!root.constraints.empty()) scanner.fail("root constraints are unsupported");
  branch.recursive_hop.vertex_name = root.name;
  branch.recursive_hop.vertex_labels = std::move(root.labels);
  branch.tail_hop.direction = scan_step(scanner, branch.tail_hop);
  auto tail = scan_spec(scanner, '(', ')');
  branch.tail_hop.vertex_name = tail.name;
  branch.tail_hop.vertex_labels = std::move(tail.labels);
  branch.tail_hop.vertex_constraints = std::move(tail.constraints);
  scanner.skip_space();
  if (!scanner.eof()) scanner.fail("unexpected text after rooted branch");
  static const std::regex window(
      R"(^\s*([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)\s*>=\s*\$arg0\s+AND\s+([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)\s*<=\s*\$arg1\s*$)",
      std::regex::icase);
  std::smatch filter;
  const std::string predicate = parts[3];
  if (!std::regex_match(predicate, filter, window) ||
      filter[1] != branch.tail_hop.vertex_name || filter[3] != filter[1] || filter[4] != filter[2])
    THROW_PARSER_EXCEPTION("Rooted branch requires an inclusive timestamp window on its terminal vertex");
  branch.window_property = filter[2];
  return {parts[1], std::move(branch)};
}

PatternAggSpec parse_pattern_agg_spec(const std::string& agg_text,
                                      const std::string& pattern_text) {
  PatternAggSpec spec;
  auto [chain_text, branch] = split_pattern_branch(pattern_text);
  spec.branch = std::move(branch);
  static const std::regex label_sum(
      R"(^\s*sum\s*\(\s*case\s+when\s+([\s\S]+?)\s+then\s+([0-9]+(?:\.[0-9]+)?)\s+else\s+([0-9]+(?:\.[0-9]+)?)\s+end\s*\)\s*$)",
      std::regex::icase);
  static const std::regex label_condition(
      R"(^\s*label\s*\(\s*([A-Za-z_][A-Za-z_0-9]*)\s*\)\s*=\s*['"]([A-Za-z_][A-Za-z_0-9]*)['"]\s*(?:OR\s+([\s\S]+))?$)",
      std::regex::icase);
  std::smatch label_fields;
  if (std::regex_match(agg_text, label_fields, label_sum)) {
    spec.kind = PatternAggKind::kSum;
    spec.label_sum = true;
    spec.label_then = std::stod(label_fields[2]);
    spec.label_else = std::stod(label_fields[3]);
    std::string conditions = label_fields[1];
    while (!conditions.empty()) {
      std::smatch condition;
      if (!std::regex_match(conditions, condition, label_condition))
        THROW_PARSER_EXCEPTION("Unsupported label-conditioned pattern sum");
      spec.label_conditions.emplace_back(condition[1], condition[2]);
      conditions = condition[3];
    }
  }
  static const std::regex difference(
      R"(^\s*min\s*\(\s*abs\s*\(\s*([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)\s*-\s*([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)\s*\)\s*\)\s*$)",
      std::regex::icase);
  std::smatch fields;
  if (spec.label_sum) {
    // Already parsed above.
  } else if (std::regex_match(agg_text, fields, difference)) {
    spec.kind = PatternAggKind::kMin; spec.absolute_difference = true;
    spec.agg_var = fields[1]; spec.agg_property = fields[2];
    spec.second_agg_var = fields[3]; spec.second_agg_property = fields[4];
  } else {
    spec.kind = parse_agg_kind(agg_text, spec.agg_var, spec.agg_property);
  }

  Scanner scanner(chain_text);
  ScannedSpec first = scan_spec(scanner, '(', ')');
  if (!is_anchor(first.name)) {
    scanner.fail("the chain must start at the $s or $t anchor");
  }
  if (!first.labels.empty() || !first.constraints.empty()) {
    scanner.fail("anchors cannot carry labels or property constraints");
  }
  spec.start_at_source = first.name == "$s";
  std::string end_anchor = spec.start_at_source ? "$t" : "$s";

  std::string terminal_anchor = first.name;
  while (true) {
    scanner.skip_space();
    if (scanner.eof()) {
      break;
    }
    PatternAggHop hop;
    hop.direction = scan_step(scanner, hop);
    ScannedSpec vertex = scan_spec(scanner, '(', ')');
    if (is_anchor(vertex.name)) {
      if (vertex.name != end_anchor) {
        scanner.fail("the chain must end at the other anchor");
      }
      if (!vertex.labels.empty() || !vertex.constraints.empty()) {
        scanner.fail("anchors cannot carry labels or property constraints");
      }
      // The terminal anchor is matched against the walked edge's own
      // endpoints, so this hop keeps its edge but has no vertex part.
      spec.hops.push_back(std::move(hop));
      terminal_anchor = vertex.name;
      break;
    }
    hop.vertex_name = vertex.name;
    hop.vertex_labels = std::move(vertex.labels);
    hop.vertex_constraints = std::move(vertex.constraints);
    spec.hops.push_back(std::move(hop));
  }
  if (terminal_anchor != end_anchor) {
    scanner.fail("the chain must end at the other anchor");
  }
  if (spec.hops.empty()) {
    THROW_PARSER_EXCEPTION(
        "pattern_agg requires a pattern with at least one edge");
  }
  scanner.skip_space();
  if (!scanner.eof()) scanner.fail("unexpected text after endpoint chain");
  if (spec.branch && !spec.label_sum)
    THROW_PARSER_EXCEPTION("Rooted timestamp branches require a label-conditioned SUM");
  canonicalize_chain_order(spec);
  if (spec.branch) {
    std::unordered_set<std::string> names;
    const auto declare = [&](const std::string& name) {
      if (!name.empty() && !names.insert(name).second)
        THROW_PARSER_EXCEPTION("Repeated pattern variable is unsupported: " + name);
    };
    for (const auto& hop : spec.hops) {
      declare(hop.edge_name);
      declare(hop.vertex_name);
    }
    if (!names.contains(spec.branch->anchor_var))
      THROW_PARSER_EXCEPTION("Unknown rooted branch anchor: " + spec.branch->anchor_var);
    declare(spec.branch->recursive_hop.edge_name);
    declare(spec.branch->recursive_hop.vertex_name);
    declare(spec.branch->tail_hop.edge_name);
    declare(spec.branch->tail_hop.vertex_name);
  }
  return spec;
}

PatternAggExpr::PatternAggExpr(std::string agg_text, std::string pattern_text,
                               std::unique_ptr<ExprBase> lower,
                               std::unique_ptr<ExprBase> upper)
    : spec_(parse_pattern_agg_spec(agg_text, pattern_text)),
      lower_(std::move(lower)), upper_(std::move(upper)),
      type_(DataTypeId::kDouble) {
  if (spec_.branch.has_value() != bool(lower_ && upper_))
    THROW_PARSER_EXCEPTION("Rooted timestamp patterns require two explicit window bounds");
}

std::unique_ptr<BindedExprBase> PatternAggExpr::bind(
    const IStorageInterface* storage, const ParamsMap& params) const {
  auto* reader = dynamic_cast<const StorageReadInterface*>(storage);
  if (reader == nullptr) {
    THROW_RUNTIME_ERROR(
        "pattern_agg can only be used as a WSHORTEST weight expression");
  }
  Value lower{DataType(DataTypeId::kTimestampMs)};
  Value upper{DataType(DataTypeId::kTimestampMs)};
  if (lower_) {
    auto lower_bound = lower_->bind(storage, params);
    auto upper_bound = upper_->bind(storage, params);
    if (!lower_bound || !upper_bound)
      THROW_RUNTIME_ERROR("Missing pattern_agg window parameter");
    lower = lower_bound->Cast<EdgeExprBase>().eval_edge(LabelTriplet{}, 0, 0, nullptr);
    upper = upper_bound->Cast<EdgeExprBase>().eval_edge(LabelTriplet{}, 0, 0, nullptr);
  }
  return std::make_unique<BindedPatternAggExpr>(*reader, spec_, lower, upper);
}

}  // namespace execution
}  // namespace neug
