/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 */
#include <rapidjson/document.h>
#include <rapidjson/istreamwrapper.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/prettywriter.h>
#include <fstream>
#include <functional>
#include <iostream>
#include <map>
#include <set>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/expression/node_expression.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/common/types/value/value.h"
#include "neug/compiler/index/bound_index_candidate_adapter.h"
#include "neug/compiler/index/computation_prefix_enumerator.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/parser/parser.h"

namespace {
using namespace neug::index;
using V = rapidjson::Value;
const V& field(const V& v, const char* key) {
  static const V absent;
  if (!v.IsObject())
    return absent;
  auto i = v.FindMember(key);
  return i == v.MemberEnd() ? absent : i->value;
}
std::string string(const V& v) {
  if (!v.IsString())
    throw std::invalid_argument("Expected a JSON string");
  return {v.GetString(), v.GetStringLength()};
}
bool flag(const V& v, const char* key) {
  const auto& f = field(v, key);
  if (f.IsNull())
    return false;
  if (!f.IsBool())
    throw std::invalid_argument(std::string(key) + " must be Boolean");
  return f.GetBool();
}
size_t number(const V& v, const char* key, size_t fallback) {
  const auto& f = field(v, key);
  if (f.IsNull())
    return fallback;
  if (!f.IsUint64())
    throw std::invalid_argument(std::string(key) + " must be unsigned");
  return f.GetUint64();
}
std::vector<std::string> strings(const V& v, const char* key) {
  std::vector<std::string> out;
  const auto& list = field(v, key);
  if (list.IsNull())
    return out;
  if (!list.IsArray())
    throw std::invalid_argument(std::string(key) + " must be an array");
  for (const auto& x : list.GetArray())
    out.push_back(string(x));
  return out;
}
void bindParameters(neug::binder::Binder& binder,
                    neug::main::ClientContext& context, const V& entry) {
  std::unordered_map<std::string, std::shared_ptr<neug::common::Value>> params;
  const auto& types = field(entry, "parameter_types");
  if (types.IsObject())
    for (auto it = types.MemberBegin(); it != types.MemberEnd(); ++it)
      params.emplace(string(it->name),
                     std::make_shared<neug::common::Value>(
                         neug::common::Value::createNullValue(
                             neug::common::LogicalType::convertFromString(
                                 string(it->value), &context))));
  binder.setInputParameters(std::move(params));
}
void validateParameterPolicy(const V& job) {
  const auto& metadata = field(job, "history_metadata");
  const auto specialized = [](const V& value) {
    return field(value, "parameter_mode").IsString() &&
           string(field(value, "parameter_mode")) == "specialized";
  };
  if (specialized(metadata) ||
      (field(metadata, "candidate_generation_allowed").IsBool() &&
       !flag(metadata, "candidate_generation_allowed")))
    throw std::invalid_argument(
        "Specialized history is execution-only: re-prepare without parameter specialization for index candidates");
  const auto& queries = field(job, "queries");
  if (!queries.IsArray())
    throw std::invalid_argument("queries must be an array");
  for (const auto& entry : queries.GetArray()) {
    if (specialized(entry))
      throw std::invalid_argument("Specialized query cannot generate parameter-independent candidates");
    if (field(entry, "parameter_mode").IsString() &&
        string(field(entry, "parameter_mode")) == "shared" &&
        field(entry, "structural_parameters").IsNull())
      throw std::invalid_argument("Shared history lacks structural parameter provenance; re-prepare it");
    if (!strings(entry, "structural_parameters").empty() &&
        strings(entry, "structural_parameter_relationships").empty())
      throw std::invalid_argument("Structural parameter relationship provenance is required");
  }
}
// This catalog is private to the offline enumeration process. A producer must
// bind against its predecessors before any of its declared outputs is visible.
// No database DDL, SET, FILL or producer execution takes place here.
YAML::Node sourceCatalog(const V& job) {
  auto schema = YAML::LoadFile(string(field(job, "schema")));
  std::map<std::string, const V*> sources;
  for (const auto& entry : field(job, "queries").GetArray())
    if (field(entry, "role").IsString() &&
        string(field(entry, "role")) == "computation_source")
      if (!sources.emplace(string(field(entry, "id")), &entry).second)
        throw std::invalid_argument("Duplicate computation source ID");
  std::set<std::string> visiting, finished;
  const auto requireUniqueTarget = [&](const std::string& target) {
    bool proved = false;
    const auto& rels = field(field(job, "constraints"), "relationships");
    if (rels.IsArray())
      for (const auto& rel : rels.GetArray())
        proved |= strings(rel, "types") == std::vector<std::string>{target} &&
                  flag(rel, "unique_endpoints");
    if (!proved)
      throw std::invalid_argument(
          "Computation source requires unique directed endpoint pairs: " +
          target);
  };
  std::function<void(const std::string&)> visit = [&](const std::string& id) {
    if (finished.contains(id))
      return;
    if (!sources.contains(id))
      throw std::invalid_argument("Unknown computation dependency: " + id);
    if (!visiting.insert(id).second)
      throw std::invalid_argument("Cyclic computation dependencies: " + id);
    const auto& entry = *sources.at(id);
    for (const auto& dep : strings(entry, "depends_on"))
      visit(dep);
    for (const auto& target :
         strings(field(field(entry, "computation_source_spec"),
                       "required_constraints"),
                 "unique_relationship_endpoints")) {
      requireUniqueTarget(target);
    }
    const auto& projections =
        field(field(entry, "computation_source_spec"), "catalog_projections");
    if (!projections.IsNull()) {
      if (!projections.IsArray())
        throw std::invalid_argument("catalog_projections must be an array");
      neug::main::MetadataManager metadata;
      metadata.updateSchema(schema);
      neug::main::ClientContext context(&metadata);
      auto parsed =
          neug::parser::Parser::parseQuery(string(field(entry, "cypher")));
      if (parsed.size() != 1)
        throw std::invalid_argument(
            "A computation source must contain one read query");
      neug::binder::Binder binder(&context);
      bindParameters(binder, context, entry);
      auto bound = binder.bindForIndexEnumeration(*parsed[0]);
      if (!binder.getParameterMap().empty() || !strings(entry, "structural_parameters").empty())
        throw std::invalid_argument("Materialized producer catalog outputs must not depend on runtime parameters");
      const auto columns = bound->getStatementResult()->getColumns();
      for (const auto& projection : projections.GetArray()) {
        if (string(field(projection, "kind")) != "edge")
          throw std::invalid_argument(
              "Only edge catalog projections are supported");
        auto target = string(field(projection, "relationship_type"));
        // Every declared edge property needs this target contract, even when
        // the optional per-producer required_constraints list was omitted.
        requireUniqueTarget(target);
        auto property = string(field(projection, "property"));
        auto type = string(field(projection, "type"));
        auto value = number(projection, "value_column", columns.size());
        if (value >= columns.size() ||
            columns[value]->getDataType().toString() != type)
          throw std::invalid_argument("Producer output type mismatch: " + id +
                                      "." + property);
        const auto& keys = field(projection, "key_columns");
        if (!keys.IsArray() || keys.Size() != 2)
          throw std::invalid_argument(
              "An edge projection requires two graph key columns");
        std::vector<std::string> labels;
        for (const auto& key : keys.GetArray()) {
          if (!key.IsUint64() || key.GetUint64() >= columns.size() ||
              columns[key.GetUint64()]->getDataType().getLogicalTypeID() !=
                  neug::common::LogicalTypeID::NODE)
            throw std::invalid_argument("Producer key must be a graph node");
          auto node = columns[key.GetUint64()]
                          ->constPtrCast<neug::binder::NodeExpression>();
          if (node->getNumEntries() != 1)
            throw std::invalid_argument(
                "Catalog projection keys require a single label");
          labels.push_back(node->getEntries()[0]->getName());
        }
        bool found = false;
        for (auto edge : schema["schema"]["edge_types"]) {
          if (edge["type_name"].as<std::string>() != target)
            continue;
          bool endpoints = false;
          for (auto pair : edge["vertex_type_pair_relations"])
            endpoints |=
                pair["source_vertex"].as<std::string>() == labels[0] &&
                pair["destination_vertex"].as<std::string>() == labels[1];
          if (!endpoints)
            throw std::invalid_argument(
                "Producer endpoint labels do not match catalog target");
          uint64_t nextPropertyId = 0;
          for (auto old : edge["properties"]) {
            if (old["property_name"].as<std::string>() == property)
              throw std::invalid_argument(
                  "Catalog projection must not overwrite a base or previous "
                  "property: " +
                  property);
            const auto oldId = old["property_id"].as<uint64_t>();
            if (oldId == std::numeric_limits<uint64_t>::max())
              throw std::invalid_argument(
                  "Catalog property ID space exhausted");
            nextPropertyId = std::max(nextPropertyId, oldId + 1);
          }
          YAML::Node p;
          p["property_id"] = nextPropertyId;
          p["property_name"] = property;
          if (type == "DOUBLE")
            p["property_type"]["primitive_type"] = "DT_DOUBLE";
          else if (type == "INT64")
            p["property_type"]["primitive_type"] = "DT_SIGNED_INT64";
          else
            throw std::invalid_argument(
                "Unsupported catalog projection scalar type: " + type);
          edge["properties"].push_back(p);
          found = true;
        }
        if (!found)
          throw std::invalid_argument("Unknown catalog projection target: " +
                                      target);
      }
    }
    visiting.erase(id);
    finished.insert(id);
  };
  for (const auto& [id, source] : sources)
    visit(id);
  return schema;
}
struct Json {
  rapidjson::Document root;
  auto& allocator() { return root.GetAllocator(); }
  V object() { return V(rapidjson::kObjectType); }
  V array() { return V(rapidjson::kArrayType); }
  V value(const std::string& s) { return V(s.data(), s.size(), allocator()); }
  V value(const char* s) { return value(std::string(s)); }
  V value(bool b) { return V(b); }
  V value(size_t n) { return V(static_cast<uint64_t>(n)); }
  V value(V v) { return v; }
  template <typename T>
  void put(V& obj, const char* key, T val) {
    obj.AddMember(value(key), value(std::move(val)), allocator());
  }
  template <typename Range>
  V list(const Range& range) {
    auto a = array();
    for (const auto& x : range)
      a.PushBack(value(x), allocator());
    return a;
  }
  V copy(const V& v) {
    V out;
    out.CopyFrom(v, allocator());
    return out;
  }
};
std::string display(const Expression& e) {
  // A NULL node is an operand of COUNT, never a materialized scalar column.
  if (e.kind == ExpressionKind::Literal && e.nullable)
    return "NULL";
  auto copy = e;
  std::function<void(Expression&)> normalizeNulls = [&](Expression& node) {
    if (node.kind == ExpressionKind::Literal && node.nullable)
      node.type = "ANY";
    for (auto& child : node.children)
      normalizeNulls(child);
  };
  normalizeNulls(copy);
  return copy.toCypher();
}
V expression(Json& j, const Expression& e) {
  auto out = j.object();
  j.put(out, "kind", static_cast<size_t>(e.kind));
  j.put(out, "name", e.name);
  j.put(out, "binding", e.binding);
  j.put(out, "type", e.type);
  j.put(out, "nullable", e.nullable);
  j.put(out, "distinct", e.distinct);
  j.put(out, "cypher", display(e));
  auto children = j.array();
  for (const auto& c : e.children)
    children.PushBack(expression(j, c), j.allocator());
  j.put(out, "children", std::move(children));
  return out;
}
V expressions(Json& j, const std::vector<Expression>& es) {
  auto out = j.array();
  for (const auto& e : es)
    out.PushBack(expression(j, e), j.allocator());
  return out;
}
Constraints constraints(const V& config) {
  Constraints c;
  c.exactArithmetic = flag(config, "exact_arithmetic");
  c.orderedExtrema = flag(config, "ordered_extrema");
  for (auto name : strings(config, "deterministic_functions"))
    c.deterministicFunctions.insert(name);
  for (auto name : strings(config, "total_functions"))
    c.totalFunctions.insert(name);
  const auto& rels = field(config, "relationships");
  if (rels.IsArray())
    for (const auto& r : rels.GetArray())
      c.relationships.push_back(
          {strings(r, "types"), flag(r, "unique_endpoints"),
           flag(r, "at_most_one_outgoing"), flag(r, "at_most_one_incoming")});
  const auto& paths = field(config, "recursive_paths");
  if (paths.IsArray())
    for (const auto& p : paths.GetArray()) {
      RecursiveConstraint r;
      r.sourceLabels = strings(p, "source_labels");
      r.destinationLabels = strings(p, "destination_labels");
      r.relationshipTypes = strings(p, "relationship_types");
      r.lowerBound = number(p, "lower_bound", 1);
      r.upperBound =
          number(p, "upper_bound", std::numeric_limits<uint64_t>::max());
      const auto& semantics = field(p, "path_semantics");
      if (!semantics.IsNull()) r.pathSemantics = string(semantics);
      r.finiteMatches = flag(p, "finite_matches");
      r.uniqueSource = flag(p, "unique_source");
      r.uniqueDestination = flag(p, "unique_destination");
      r.uniquePath = flag(p, "unique_path");
      c.recursivePaths.push_back(std::move(r));
    }
  return c;
}
std::vector<Carrier> carriers(const V& config) {
  if (!config.IsArray())
    throw std::invalid_argument("carriers must be an explicit array");
  std::vector<Carrier> out;
  for (const auto& p : config.GetArray()) {
    Carrier c;
    auto kind = string(field(p, "kind"));
    if (kind == "vertex")
      c.kind = CarrierKind::VertexProperties;
    else if (kind == "edge")
      c.kind = CarrierKind::ExistingEdgeProperties;
    else if (kind == "derived_edge")
      c.kind = CarrierKind::DerivedEdge;
    else
      throw std::invalid_argument("Unknown carrier kind: " + kind);
    c.sourceLabels = strings(p, "source_labels");
    c.destinationLabels = strings(p, "destination_labels");
    if (!field(p, "relationship_type").IsNull())
      c.relationshipType = string(field(p, "relationship_type"));
    c.uniqueKey = flag(p, "unique_key");
    c.coversAllKeys = flag(p, "covers_all_keys");
    c.preservesNull = flag(p, "preserves_null");
    c.preservesGroupPresence = flag(p, "preserves_group_presence");
    c.resolvesDestinationId = flag(p, "resolves_destination_id");
    for (auto type : strings(p, "scalar_types"))
      c.scalarTypes.insert(type);
    out.push_back(std::move(c));
  }
  return out;
}
V candidate(Json& j, const Candidate& c) {
  auto out = j.object();
  j.put(out, "definition_key", c.definitionKey);
  j.put(out, "logical_definition_key", c.logicalDefinitionKey);
  auto validation = j.object();
  j.put(validation, "semantic_proof", "rule_checked_under_declared_contracts");
  j.put(validation, "source_binding", "passed");
  j.put(validation, "parameter_independence", "no_runtime_parameters_or_parameter_derived_path_bounds");
  j.put(validation, "catalog", "job_schema_and_declared_producer_outputs");
  j.put(validation, "execution_equivalence", "not_checked_per_candidate");
  j.put(validation, "performance", "not_measured");
  j.put(out, "validation", std::move(validation));
  if (!c.storage)
    throw std::logic_error("An emitted candidate must have a physical carrier");
  const auto& s = *c.storage;
  auto storage = j.object();
  j.put(storage, "kind",
        s.kind == CarrierKind::VertexProperties         ? "vertex"
        : s.kind == CarrierKind::ExistingEdgeProperties ? "edge"
                                                        : "derived_edge");
  j.put(storage, "structural_key", s.structuralKey());
  j.put(storage, "source_labels", j.list(s.sourceLabels));
  j.put(storage, "destination_labels", j.list(s.destinationLabels));
  j.put(storage, "relationship_type", s.relationshipType);
  j.put(storage, "unique_key", s.uniqueKey);
  j.put(storage, "covers_all_keys", s.coversAllKeys);
  j.put(storage, "preserves_null", s.preservesNull);
  j.put(storage, "preserves_group_presence", s.preservesGroupPresence);
  j.put(storage, "resolves_destination_id", s.resolvesDestinationId);
  j.put(storage, "scalar_types", j.list(s.scalarTypes));
  j.put(out, "storage", std::move(storage));
  j.put(out, "kind", static_cast<size_t>(c.kind));
  j.put(out, "source_query", c.toCypher());
  j.put(out, "keys", j.list(c.keys));
  auto nodes = j.array();
  for (const auto& n : c.nodes) {
    auto node = j.object();
    j.put(node, "binding", n.binding);
    j.put(node, "labels", j.list(n.labels));
    nodes.PushBack(std::move(node), j.allocator());
  }
  j.put(out, "nodes", std::move(nodes));
  auto cols = j.array();
  for (const auto& c : c.columns) {
    auto col = j.object();
    j.put(col, "kind", static_cast<size_t>(c.kind));
    j.put(col, "type", c.type);
    j.put(col, "distinct", c.distinct);
    j.put(col, "structural_key", c.structuralKey());
    if (c.expression)
      j.put(col, "expression", expression(j, *c.expression));
    cols.PushBack(std::move(col), j.allocator());
  }
  j.put(out, "columns", std::move(cols));
  j.put(out, "predicates", expressions(j, c.predicates));
  return out;
}
V queryPart(Json& j, const QueryPart& q) {
  // Complete stage structure is needed to render a real whole-query rewrite.
  // remaining_pattern alone loses OPTIONAL boundaries, ON predicates, isolated
  // nodes and recursive semantics, and is insufficient for safe multi-view use.
  auto stage = j.object(), nodes = j.array(), relationships = j.array();
  for (const auto& n : q.nodes) {
    auto node = j.object();
    j.put(node, "binding", n.binding);
    j.put(node, "labels", j.list(n.labels));
    j.put(node, "primary_key", n.primaryKey);
    j.put(node, "primary_key_type", n.primaryKeyType);
    nodes.PushBack(std::move(node), j.allocator());
  }
  for (const auto& r : q.relationships) {
    auto relationship = j.object();
    j.put(relationship, "binding", r.binding);
    j.put(relationship, "source", r.source);
    j.put(relationship, "destination", r.destination);
    j.put(relationship, "types", j.list(r.types));
    j.put(relationship, "directed", r.directed);
    j.put(relationship, "recursive", r.recursive);
    j.put(relationship, "lower_bound", r.lowerBound);
    j.put(relationship, "upper_bound", r.upperBound);
    j.put(relationship, "path_semantics", r.pathSemantics);
    j.put(relationship, "match_group", r.matchGroup);
    relationships.PushBack(std::move(relationship), j.allocator());
  }
  auto clauses = j.array();
  for (const auto& c : q.clauses) {
    auto clause = j.object();
    j.put(clause, "position", c.position);
    j.put(clause, "optional", c.optional);
    j.put(clause, "nodes", j.list(c.nodes));
    j.put(clause, "relationships", j.list(c.relationships));
    j.put(clause, "predicates", expressions(j, c.predicates));
    j.put(clause, "bound_before", j.list(c.boundBefore));
    j.put(clause, "introduced", j.list(c.introduced));
    clauses.PushBack(std::move(clause), j.allocator());
  }
  j.put(stage, "nodes", std::move(nodes));
  j.put(stage, "relationships", std::move(relationships));
  j.put(stage, "clauses", std::move(clauses));
  j.put(stage, "input_bindings", j.list(q.inputBindings));
  j.put(stage, "aggregates", expressions(j, q.aggregates));
  j.put(stage, "group_by", expressions(j, q.groupBy));
  j.put(stage, "outputs", expressions(j, q.outputs));
  j.put(stage, "distinct", q.distinct);
  j.put(stage, "predicates", expressions(j, q.predicates));
  j.put(stage, "unsupported_reason", q.unsupportedReason);
  return stage;
}
V usage(Json& j, const Usage& u, const QueryPart& q) {
  auto out = j.object();
  j.put(out, "source", u.source);
  j.put(out, "scope", u.scope);
  if (u.scope == "prefix") {
    j.put(out, "replaced_through_part", u.replacedThroughPart);
    j.put(out, "residual_query", u.residualQuery);
  }
  j.put(out, "definitions", j.list(u.definitions));
  auto aliases = j.object();
  for (const auto& [binding, name] : q.bindingNames)
    if (!name.empty())
      j.put(aliases, binding.c_str(), name);
  j.put(out, "aliases", std::move(aliases));
  j.put(out, "query_part_ref", q.source);
  j.put(out, "remaining_relationships", j.list(u.remainingRelationships));
  auto patterns = j.array();
  for (auto pos : u.remainingRelationships) {
    const auto& r = q.relationships.at(pos);
    std::string types;
    for (const auto& type : r.types)
      types += (types.empty() ? ":" : "|") + type;
    if (r.recursive)
      types += "*" + std::to_string(r.lowerBound) + ".." +
               (r.upperBound == std::numeric_limits<uint64_t>::max()
                    ? ""
                    : std::to_string(r.upperBound));
    auto text =
        "(" + Expression::variable(q.nodes.at(r.source).binding).toCypher() +
        ")-[" + Expression::variable(r.binding).toCypher() + types + "]" +
        (r.directed ? "->" : "-") + "(" +
        Expression::variable(q.nodes.at(r.destination).binding).toCypher() +
        ")";
    patterns.PushBack(j.value(text), j.allocator());
  }
  j.put(out, "remaining_pattern", std::move(patterns));
  j.put(out, "group_by", expressions(j, q.groupBy));
  j.put(out, "outputs", expressions(j, q.outputs));
  j.put(out, "distinct", q.distinct);
  j.put(out, "singleton_empty_input", q.singletonEmptyInput);
  j.put(out, "forbid_edge_reuse", q.forbidEdgeReuse);
  j.put(out, "remaining_filters", expressions(j, u.remainingFilters));
  auto edgeIdentity = j.array();
  for (const auto& [clause, predicate] : u.edgeIdentityPredicates) {
    auto row = j.object();
    j.put(row, "clause", clause);
    j.put(row, "expression", expression(j, predicate));
    edgeIdentity.PushBack(std::move(row), j.allocator());
  }
  j.put(out, "edge_identity_predicates", std::move(edgeIdentity));
  j.put(out, "post_expressions", expressions(j, q.postExpressions));
  auto reads = j.array();
  for (const auto& r : u.reads) {
    auto read = j.object();
    j.put(read, "optional", r.optional);
    j.put(read, "clause", r.clause);
    j.put(read, "covered_relationships", j.list(r.relationships));
    j.put(read, "match_predicates", expressions(j, r.matchPredicates));
    j.put(read, "null_bindings", j.list(r.nullBindings));
    j.put(read, "carriers", j.list(r.carriers));
    auto bindings = j.object(), cols = j.object(), defaults = j.object();
    for (const auto& [src, dst] : r.bindings)
      j.put(bindings, src.c_str(), dst);
    for (const auto& [src, dst] : r.columns)
      j.put(cols, src.c_str(), dst);
    for (const auto& [col, e] : r.noMatchProjections)
      j.put(defaults, std::to_string(col).c_str(), expression(j, e));
    j.put(read, "bindings", std::move(bindings));
    j.put(read, "columns", std::move(cols));
    j.put(read, "no_match_projections", std::move(defaults));
    reads.PushBack(std::move(read), j.allocator());
  }
  j.put(out, "reads", std::move(reads));
  auto recipes = j.array();
  for (const auto& r : u.recoveries) {
    auto rec = j.object();
    j.put(rec, "aggregate", expression(j, q.aggregates.at(r.aggregate)));
    j.put(rec, "rule", r.rule);
    j.put(rec, "required_columns", j.list(r.requiredColumns));
    j.put(rec, "reads", j.list(r.reads));
    if (r.outsideExpression)
      j.put(rec, "outside_expression", expression(j, *r.outsideExpression));
    if (r.noMatchOperand)
      j.put(rec, "no_match_operand", expression(j, *r.noMatchOperand));
    if (!r.deduplicateBindings.empty())
      j.put(rec, "deduplicate_bindings", j.list(r.deduplicateBindings));
    recipes.PushBack(std::move(rec), j.allocator());
  }
  j.put(out, "recoveries", std::move(recipes));
  return out;
}
}  // namespace

int main(int argc, char** argv) {
  try {
    if (argc != 3) {
      std::cerr
          << "Usage: enumerate_bi_history prepared-history.json output.json\n";
      return 2;
    }
    std::ifstream input(argv[1]);
    if (!input)
      throw std::runtime_error("Cannot open input");
    rapidjson::IStreamWrapper stream(input);
    rapidjson::Document job;
    job.ParseStream(stream);
    if (job.HasParseError() || !job.IsObject())
      throw std::invalid_argument("Invalid JSON job");
    validateParameterPolicy(job);
    auto proof = constraints(field(job, "constraints"));
    auto stores = carriers(field(job, "carriers"));
    Limits limits;
    const auto& l = field(job, "limits");
    const bool paperMode = flag(l, "paper_mode");
    limits.path = number(l, "path", paperMode ? 4 : 3);
    limits.columns = number(l, "columns", 3);
    limits.local = number(l, "local", 128);
    limits.views = number(l, "views", paperMode ? 3 : 2);
    limits.canonicalPermutations = number(l, "definition_permutations", 4096);
    limits.maxGenerated = number(l, "max_generated", 100000);
    limits.maxCombinations = number(l, "max_combinations", 100000);
    limits.predicateSubsets = number(l, "predicate_subsets", paperMode ? 1 : 64);
    limits.simplePathsOnly = paperMode || flag(l, "simple_paths_only");
    limits.complete = field(l, "complete").IsNull() || flag(l, "complete");
    limits.prefixes = flag(l, "prefixes");
    const auto readProperties = [&](const char* name, auto& properties) {
      const auto& value = field(field(job, "constraints"), name);
      if (value.IsNull())
        return;
      if (!value.IsObject())
        throw std::invalid_argument(std::string(name) + " must be an object");
      for (auto it = value.MemberBegin(); it != value.MemberEnd(); ++it) {
        if (!it->value.IsArray())
          throw std::invalid_argument(std::string(name) +
                                      " values must be arrays");
        for (const auto& property : it->value.GetArray())
          properties[string(it->name)].insert(string(property));
      }
    };
    readProperties("unique_properties", proof.uniqueProperties);
    readProperties("non_null_properties", proof.nonNullProperties);
    const auto& queries = field(job, "queries");
    if (!queries.IsArray())
      throw std::invalid_argument("queries must be an array");
    neug::main::MetadataManager metadata;
    metadata.updateSchema(sourceCatalog(job));
    neug::main::ClientContext context(&metadata);
    Json j;
    j.root.SetObject();
    j.put(j.root, "format_version", size_t{2});
    j.put(j.root, "input", j.copy(job));
    auto coverage = j.array(), uses = j.array(), querySearch = j.array();
    auto queryParts = j.object();
    std::map<std::string, Candidate> definitions;
    // Reuse binding only for identical emitted computations. Existing-edge
    // targets can add different physical domain restrictions to the source.
    std::map<std::string, std::string> sourceBindingErrors;
    size_t sourceBindingsReused = 0;
    std::set<std::string> seenIds;
    for (const auto& entry : queries.GetArray()) {
      auto id = string(field(entry, "id"));
      if (!seenIds.insert(id).second)
        throw std::invalid_argument("Duplicate template ID: " + id);
      try {
        auto parsed =
            neug::parser::Parser::parseQuery(string(field(entry, "cypher")));
        if (parsed.size() != 1)
          throw std::invalid_argument("Exactly one read statement is required");
        neug::binder::Binder binder(&context);
        bindParameters(binder, context, entry);
        auto bound = binder.bindForIndexEnumeration(*parsed[0]);
        auto parts = extractQueryParts(*bound, proof, id);
        auto queryLimits = limits;
        for (const auto& alias : strings(entry, "structural_parameter_relationships")) {
          size_t found = 0;
          for (const auto& part : parts)
            for (const auto& rel : part.relationships)
              if (part.bindingNames.at(rel.binding) == alias) {
                if (!rel.recursive)
                  throw std::invalid_argument("Structural parameter must identify a recursive relationship");
                queryLimits.runtimeBoundRelationships.insert(rel.binding);
                ++found;
              }
          if (found != 1)
            throw std::invalid_argument("Structural parameter relationship alias must resolve uniquely: " + alias);
        }
        for (const auto& part : parts)
          j.put(queryParts, part.source.c_str(), queryPart(j, part));
        // Local stages and exact prefixes consume one budget per input query.
        // Preserve local per-stage work counters; prefix work is reported once
        // in query_search because one boundary can yield several physical uses.
        size_t generated = 0, combinations = 0;
        bool queryTruncated = false;
        auto exhausted = [&] {
          return (limits.maxGenerated && generated >= limits.maxGenerated) ||
                 (limits.maxCombinations &&
                  combinations >= limits.maxCombinations);
        };
        auto remaining = [&] {
          auto left = queryLimits;
          if (limits.maxGenerated)
            left.maxGenerated = limits.maxGenerated - generated;
          if (limits.maxCombinations)
            left.maxCombinations = limits.maxCombinations - combinations;
          return left;
        };
        std::vector<EnumerationResult> stageResults;
        std::vector<std::string> stageErrors;
        for (const auto& part : parts) {
          EnumerationResult result;
          std::string error;
          if (exhausted()) {
            result.truncated = true;
            result.diagnostics.push_back(
                {part.source, "Query work budget exhausted before this stage"});
          } else {
            try {
              result =
                  enumerateCandidates({part}, proof, stores, remaining(), true);
            } catch (const std::exception& e) { error = e.what(); }
          }
          generated += result.generated;
          combinations += result.combinations;
          queryTruncated |= result.truncated;
          stageResults.push_back(std::move(result));
          stageErrors.push_back(std::move(error));
        }
        const auto localGenerated = generated, localCombinations = combinations;
        EnumerationResult prefixes;
        if (limits.prefixes) {
          if (exhausted()) {
            prefixes.truncated = true;
          } else {
            prefixes = enumerateComputationPrefixes(
                string(field(entry, "cypher")), *bound, stores, remaining(),
                proof.uniqueProperties, id, proof);
          }
          generated += prefixes.generated;
          combinations += prefixes.combinations;
          queryTruncated |= prefixes.truncated;
        }
        auto search = j.object();
        j.put(search, "query", id);
        j.put(search, "budget_scope", "query");
        j.put(search, "generated", generated);
        j.put(search, "combinations", combinations);
        j.put(search, "local_generated", localGenerated);
        j.put(search, "local_combinations", localCombinations);
        j.put(search, "prefix_generated", prefixes.generated);
        j.put(search, "prefix_combinations", prefixes.combinations);
        j.put(search, "predicate_subsets_per_computation", limits.predicateSubsets);
        j.put(search, "max_index_reads_per_usage", limits.views);
        j.put(search, "physical_index_count", std::string("distinct_definition_ids; repeated_reads_share_storage"));
        j.put(search, "definition_permutations_per_candidate", limits.canonicalPermutations);
        j.put(search, "predicate_subset_order", "all_safe_then_empty_then_cardinality");
        j.put(search, "truncated", queryTruncated);
        querySearch.PushBack(std::move(search), j.allocator());
        std::map<std::string, const Candidate*> prefixDefinitions;
        for (const auto& c : prefixes.candidates)
          prefixDefinitions.emplace(c.definitionKey, &c);
        for (size_t stage = 0; stage < parts.size(); ++stage) {
          const auto& part = parts[stage];
          auto& result = stageResults[stage];
          for (const auto& use : prefixes.uses) {
            if (use.source != part.source)
              continue;
            result.uses.push_back(use);
            for (const auto& key : use.definitions)
              if (auto found = prefixDefinitions.find(key);
                  found != prefixDefinitions.end())
                result.candidates.push_back(*found->second);
          }
          for (const auto& diagnostic : prefixes.diagnostics)
            if (diagnostic.source == part.source ||
                (stage == 0 && diagnostic.source == id))
              result.diagnostics.push_back(diagnostic);
          result.truncated |= prefixes.truncated;
          auto row = j.object();
          j.put(row, "query", id);
          j.put(row, "source", part.source);
          j.put(row, "counter_scope", "local_stage");
          try {
            if (!stageErrors[stage].empty())
              throw std::runtime_error(stageErrors[stage]);
            // Verify emitted computations using the real parser and binder.
            std::set<std::string> invalid;
            for (const auto& c : result.candidates) {
              auto [checkResult, inserted] =
                  sourceBindingErrors.try_emplace(c.toCypher());
              if (inserted) {
                try {
                  auto source = neug::parser::Parser::parseQuery(c.toCypher());
                  neug::binder::Binder check(&context);
                  check.bindForIndexEnumeration(*source.at(0));
                  if (!check.getParameterMap().empty())
                    throw std::invalid_argument("Generated build source contains a runtime parameter");
                } catch (const std::exception& e) {
                  checkResult->second = e.what();
                }
              } else {
                ++sourceBindingsReused;
              }
              if (!checkResult->second.empty()) {
                invalid.insert(c.definitionKey);
                result.diagnostics.push_back(
                    {part.source,
                     std::string("Generated source failed to bind: ") +
                         checkResult->second});
              }
            }
            std::set<std::string> used;
            for (const auto& u : result.uses) {
              bool valid = true;
              for (const auto& key : u.definitions)
                if (invalid.contains(key))
                  valid = false;
              if (!valid)
                continue;
              auto exportedUse = usage(j, u, part);
              const bool producer =
                  field(entry, "role").IsString() &&
                  string(field(entry, "role")) == "computation_source";
              j.put(exportedUse, "requires_computation_sources",
                    j.list(strings(entry,
                                   producer ? "depends_on"
                                            : "computation_source_query_ids")));
              uses.PushBack(std::move(exportedUse), j.allocator());
              used.insert(u.definitions.begin(), u.definitions.end());
            }
            for (const auto& c : result.candidates)
              if (used.contains(c.definitionKey))
                definitions.try_emplace(c.definitionKey, c);
            j.put(row, "status",
                  !used.empty()                ? "candidates"
                  : result.diagnostics.empty() ? (part.relationships.empty() ? "not_applicable" : "no_candidate")
                                               : "unsupported");
            if (!used.empty() || (result.diagnostics.empty() && !part.relationships.empty()))
              j.put(row, "candidates", used.size());
            j.put(row, "generated", result.generated);
            j.put(row, "combinations", result.combinations);
            j.put(row, "truncated", result.truncated);
            auto rejected = j.object();
            for (const auto& [reason, count] : result.rejections)
              j.put(rejected, reason.c_str(), count);
            j.put(row, "rejections", std::move(rejected));
            auto pruned = j.object();
            for (const auto& [reason, count] : result.pruned)
              j.put(pruned, reason.c_str(), count);
            j.put(row, "pruned", std::move(pruned));
            auto reasons = j.array();
            for (const auto& d : result.diagnostics)
              reasons.PushBack(j.value(d.reason), j.allocator());
            if (used.empty() && result.diagnostics.empty())
              reasons.PushBack(
                  j.value(part.relationships.empty()
                              ? "No nonempty path in this stage"
                              : "No complete replacement proved under the "
                                "supplied constraints, carriers and limits"),
                  j.allocator());
            j.put(row, "reasons", std::move(reasons));
          } catch (const std::exception& e) {
            j.put(row, "status", "error");
            j.put(row, "reasons", j.list(std::vector<std::string>{e.what()}));
          }
          coverage.PushBack(std::move(row), j.allocator());
        }
      } catch (const std::exception& e) {
        auto row = j.object();
        j.put(row, "query", id);
        j.put(row, "source", id);
        j.put(row, "status", "bind_error");
        j.put(row, "reasons", j.list(std::vector<std::string>{e.what()}));
        coverage.PushBack(std::move(row), j.allocator());
      }
    }
    auto candidates = j.array();
    for (const auto& [key, c] : definitions)
      candidates.PushBack(candidate(j, c), j.allocator());
    j.put(j.root, "candidates", std::move(candidates));
    j.put(j.root, "uses", std::move(uses));
    j.put(j.root, "coverage", std::move(coverage));
    j.put(j.root, "query_search", std::move(querySearch));
    j.put(j.root, "query_parts", std::move(queryParts));
    auto validation = j.object();
    j.put(validation, "source_bindings_checked", sourceBindingErrors.size());
    j.put(validation, "source_bindings_reused", sourceBindingsReused);
    j.put(j.root, "validation", std::move(validation));
    std::ofstream output(argv[2]);
    if (!output)
      throw std::runtime_error("Cannot open output");
    rapidjson::OStreamWrapper outputStream(output);
    rapidjson::PrettyWriter<rapidjson::OStreamWrapper> writer(outputStream);
    j.root.Accept(writer);
    output << '\n';
    if (!output)
      throw std::runtime_error("Failed to write output");
    std::cerr << definitions.size() << " candidate definitions exported\n";
  } catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
  }
  return 0;
}
