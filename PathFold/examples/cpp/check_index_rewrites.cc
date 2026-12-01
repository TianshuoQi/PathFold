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
// Compile-only production rewrite checks. This program deliberately has no
// NeugDB, execution engine, persistent catalog directory or FILL executor.
#include <rapidjson/document.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/prettywriter.h>
#include <yaml-cpp/yaml.h>

#include <algorithm>
#include <cstdlib>
#include <fstream>
#include <iostream>
#include <map>
#include <set>
#include <sstream>
#include <stdexcept>
#include <tuple>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/rewriter/bound_rewrite_trace.h"
#include "neug/compiler/binder/expression/case_expression.h"
#include "neug/compiler/binder/expression/parameter_expression.h"
#include "neug/compiler/binder/expression/property_expression.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/common/types/value/value.h"
#include "neug/compiler/gopt/g_alias_manager.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/main/prepared_statement.h"
#include "neug/compiler/parser/copy.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/query/regular_query.h"
#include "neug/compiler/planner/operator/extend/logical_extend.h"
#include "neug/compiler/planner/operator/logical_aggregate.h"
#include "neug/compiler/planner/operator/logical_distinct.h"
#include "neug/compiler/planner/operator/logical_filter.h"
#include "neug/compiler/planner/operator/logical_get_v.h"
#include "neug/compiler/planner/operator/logical_hash_join.h"
#include "neug/compiler/planner/operator/logical_order_by.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/execution_cost.h"
#include "neug/compiler/planner/operator/persistent/logical_set.h"
#include "neug/compiler/planner/operator/logical_projection.h"
#include "neug/compiler/planner/operator/logical_unwind.h"
#include "neug/compiler/planner/operator/scan/logical_scan_node_table.h"

namespace {
using J = rapidjson::Value;
using Context = neug::main::ClientContext;
using Metadata = neug::main::MetadataManager;
using Read = std::pair<neug::common::table_id_t, std::string>;
using Reads = std::set<Read>;
using RuntimeParameters = std::set<std::tuple<std::string, std::string, bool>>;
using Contract = std::vector<std::pair<std::string, std::string>>;

const J& field(const J& object, const char* name) {
  static const J absent;
  if (!object.IsObject()) return absent;
  const auto found = object.FindMember(name);
  return found == object.MemberEnd() ? absent : found->value;
}
std::string string(const J& value) {
  if (!value.IsString()) throw std::invalid_argument("Expected a JSON string");
  return {value.GetString(), value.GetStringLength()};
}
std::string readFile(const std::string& path) {
  std::ifstream file(path);
  if (!file) throw std::invalid_argument("Cannot read " + path);
  std::ostringstream result;
  result << file.rdbuf();
  return result.str();
}
struct Json {
  rapidjson::Document root;
  Json() { root.SetObject(); }
  J text(const std::string& value) {
    return J(value.data(), value.size(), root.GetAllocator());
  }
  void put(J& object, const char* key, J value) {
    object.AddMember(text(key), value, root.GetAllocator());
  }
  void put(J& object, const char* key, const std::string& value) {
    put(object, key, text(value));
  }
  void put(J& object, const char* key, bool value) {
    put(object, key, J(value));
  }
  void put(J& object, const char* key, uint64_t value) {
    put(object, key, J(value));
  }
  J strings(const std::vector<std::string>& values) {
    J result(rapidjson::kArrayType);
    for (const auto& value : values)
      result.PushBack(text(value), root.GetAllocator());
    return result;
  }
  J parsed(const std::string& text) {
    rapidjson::Document parsed;
    parsed.Parse(text.data(), text.size());
    if (parsed.HasParseError()) throw std::runtime_error("Invalid bound trace JSON");
    return J(parsed, root.GetAllocator());
  }
  void save(const std::string& path) {
    std::ofstream file(path);
    if (!file) throw std::invalid_argument("Cannot write " + path);
    rapidjson::OStreamWrapper stream(file);
    rapidjson::PrettyWriter<rapidjson::OStreamWrapper> writer(stream);
    root.Accept(writer);
    file << '\n';
    if (!file) throw std::runtime_error("Failed to write " + path);
  }
};

void requireReadQuery(const std::string& cypher, bool allowPropertyUpdates = false) {
  auto parsed = neug::parser::Parser::parseQuery(cypher);
  if (parsed.size() != 1 || parsed[0]->getStatementType() !=
                                neug::common::StatementType::QUERY)
    throw std::invalid_argument("Expected exactly one original read query");
  const auto& query = parsed[0]->cast<neug::parser::RegularQuery>();
  const auto checkPart = [allowPropertyUpdates](const auto& part) {
    if (part.getNumUpdatingClauses() && !allowPropertyUpdates)
      throw std::invalid_argument("Updating queries are not supported by this probe");
  };
  const auto checkSingle = [&](const auto& single) {
    checkPart(single);
    for (uint32_t i = 0; i < single.getNumQueryParts(); ++i)
      checkPart(*single.getQueryPart(i));
  };
  for (const auto& part : query.getPreQueryPart()) checkPart(part);
  for (uint64_t i = 0; i < query.getNumSingleQueries(); ++i)
    checkSingle(*query.getSingleQuery(i));
  if (const auto* post = query.getPostSingleQuery()) checkSingle(*post);
}

// Collect typed property accesses from actual logical operator expressions.
// Graph handles support late property fetch: GExprConverter::convertProperty
// emits a tagged property access even if no scan/getV property list contains
// it. Never enumerate a NodeExpression's schema-wide property list; those
// properties merely exist and are not evidence of a read.
void collectExpressionReads(const neug::binder::Expression& expression,
                            Context& context, Reads& reads,
                            RuntimeParameters* parameters = nullptr) {
  if (parameters) {
    if (const auto* parameter =
            dynamic_cast<const neug::binder::ParameterExpression*>(&expression))
      parameters->emplace(parameter->getName(), parameter->getDataType().toString(),
                          parameter->hasValue());
  }
  if (const auto* property =
          dynamic_cast<const neug::binder::PropertyExpression*>(&expression)) {
    for (const auto* table : context.getCatalog()->getTableEntries(
             context.getTransaction())) {
      if (property->hasProperty(table->getTableID()))
        reads.emplace(table->getTableID(), property->getPropertyName());
    }
  }
  if (const auto* caseExpression =
          dynamic_cast<const neug::binder::CaseExpression*>(&expression)) {
    for (uint64_t i = 0; i < caseExpression->getNumCaseAlternatives(); ++i) {
      const auto* alternative = caseExpression->getCaseAlternative(i);
      if (alternative->whenExpression)
        collectExpressionReads(*alternative->whenExpression, context, reads, parameters);
      if (alternative->thenExpression)
        collectExpressionReads(*alternative->thenExpression, context, reads, parameters);
    }
    if (const auto& otherwise = caseExpression->getElseExpression())
      collectExpressionReads(*otherwise, context, reads, parameters);
  }
  for (const auto& child : expression.getChildren())
    collectExpressionReads(*child, context, reads, parameters);
}
void collectReads(const neug::planner::LogicalOperator& op,
                  Context& context, Reads& reads, Reads& semanticReads,
                  RuntimeParameters& parameters) {
  using namespace neug::planner;
  const auto expression = [&](const auto& value) {
    collectExpressionReads(*value, context, reads);
    collectExpressionReads(*value, context, semanticReads, &parameters);
  };
  const auto collect = [&](const auto& read) {
    // Passing a whole node through WITH/RETURN can expand the scan payload to
    // every schema property, including newly declared FILL columns. Retain
    // these physical reads for diagnostics, but they do not prove the query
    // evaluates that property. Its actual consumer or predicate does.
    for (const auto& property : read.getProperties())
      collectExpressionReads(*property, context, reads);
    if (const auto& predicate = read.getPredicates())
      expression(predicate);
  };
  const auto expressions = [&](const auto& values) {
    for (const auto& value : values) expression(value);
  };
  switch (op.getOperatorType()) {
  case LogicalOperatorType::EMPTY_RESULT:
    return;
  case LogicalOperatorType::SCAN_NODE_TABLE:
    collect(op.constCast<LogicalScanNodeTable>());
    break;
  case LogicalOperatorType::GET_V:
    collect(op.constCast<LogicalGetV>());
    break;
  case LogicalOperatorType::EXTEND: {
    const auto& extend = op.constCast<LogicalExtend>();
    collect(extend);
    for (const auto id : extend.getRel()->getTableIDs()) {
      reads.emplace(id, "");
      semanticReads.emplace(id, "");
    }
    break;
  }
  case LogicalOperatorType::PROJECTION:
    expressions(op.constCast<LogicalProjection>().getExpressionsToProject());
    break;
  case LogicalOperatorType::AGGREGATE: {
    const auto& aggregate = op.constCast<LogicalAggregate>();
    expressions(aggregate.getAllKeys());
    expressions(aggregate.getAggregates());
    break;
  }
  case LogicalOperatorType::FILTER:
    expression(op.constCast<LogicalFilter>().getPredicate());
    break;
  case LogicalOperatorType::HASH_JOIN:
    for (const auto& [left, right] : op.constCast<LogicalHashJoin>().getJoinConditions()) {
      expression(left);
      expression(right);
    }
    break;
  case LogicalOperatorType::ORDER_BY:
    expressions(op.constCast<LogicalOrderBy>().getExpressionsToOrderBy());
    break;
  case LogicalOperatorType::DISTINCT: {
    const auto& distinct = op.constCast<LogicalDistinct>();
    expressions(distinct.getKeys());
    expressions(distinct.getPayloads());
    break;
  }
  case LogicalOperatorType::UNWIND:
    expression(op.constCast<LogicalUnwind>().getInExpr());
    break;
  case LogicalOperatorType::SET_PROPERTY:
    for (const auto& info : op.constCast<LogicalSetProperty>().getInfos())
      expression(info.columnData);
    break;
  default: break;
  }
  for (const auto& child : op.getChildren())
    collectReads(*child, context, reads, semanticReads, parameters);
}

Contract outputContract(const neug::main::PreparedStatement& prepared) {
  if (!prepared.isReadOnly() && prepared.getStatementResult()->getColumns().empty()) return {};
  const auto& plan = *prepared.logicalPlan;
  neug::gopt::GAliasManager aliases(plan);
  const auto expressions = plan.getOutputExpressions();
  const auto names = prepared.getStatementResult()->getColumnNames();
  Contract result;
  for (size_t i = 0; i < expressions.size(); ++i) {
    const auto& expression = expressions[i];
    const auto alias = aliases.getGAliasName(
        aliases.getAliasId(expression->getUniqueName()));
    const auto name = alias.queryName.has_value()
        ? (names.size() == expressions.size() ? names[i] : alias.queryName.value())
        : alias.uniqueName;
    result.emplace_back(name, expression->getDataType().toString());
  }
  return result;
}
J contractJson(Json& json, const Contract& contract) {
  J result(rapidjson::kArrayType);
  for (const auto& [name, type] : contract) {
    J column(rapidjson::kObjectType);
    json.put(column, "name", name);
    json.put(column, "type", type);
    result.PushBack(column, json.root.GetAllocator());
  }
  return result;
}
J readsJson(Json& json, const Reads& reads, Context& context) {
  J result(rapidjson::kArrayType);
  for (const auto& [id, property] : reads) {
    const auto* table = context.getCatalog()->getTableCatalogEntry(
        context.getTransaction(), id);
    J read(rapidjson::kObjectType);
    json.put(read, "table", table->getName());
    json.put(read, "table_id", uint64_t(id));
    json.put(read, "kind", std::string(property.empty() ? "relationship" : "property"));
    if (!property.empty()) json.put(read, "property", property);
    result.PushBack(read, json.root.GetAllocator());
  }
  return result;
}
J parametersJson(Json& json, const RuntimeParameters& parameters) {
  J result(rapidjson::kArrayType);
  for (const auto& [name, type, hasValue] : parameters) {
    J parameter(rapidjson::kObjectType);
    json.put(parameter, "name", name);
    json.put(parameter, "type", type);
    json.put(parameter, "has_compile_time_value", hasValue);
    result.PushBack(parameter, json.root.GetAllocator());
  }
  return result;
}

struct Candidate {
  std::string id;
  bool registered = false;
  std::string error;
  std::vector<std::string> entries;
  Reads physicalReads;
  Reads ownedReads;
  std::vector<std::string> witnesses;
  std::vector<std::vector<std::string>> witnessRequires;
};

void registerCandidate(const J& input, Candidate& candidate, Context& context,
                       const Reads& previousClaims, const Reads& previousOwnership) {
  auto* catalog = context.getCatalog();
  auto* transaction = context.getTransaction();
  if (!catalog->getCatalogDirectory().empty())
    throw std::logic_error("The compile-only catalog must never have a directory");
  std::set<std::string> previous;
  for (const auto* entry : catalog->getExtendedIndexEntries(transaction))
    previous.insert(entry->getName());
  try {
    const auto& fills = field(input, "fills");
    if (!fills.IsArray() || fills.Empty())
      throw std::invalid_argument("fills must be a nonempty array");
    for (const auto& fill : fills.GetArray()) {
      auto parsed = neug::parser::Parser::parseQuery(string(fill));
      if (parsed.size() != 1 || parsed[0]->getStatementType() !=
                                    neug::common::StatementType::COPY_FROM)
        throw std::invalid_argument("Each fills item must be exactly one FILL statement");
      const auto& copy = parsed[0]->cast<neug::parser::CopyFrom>();
      if (!copy.createIndex() || copy.getFillSourceQuery().empty())
        throw std::invalid_argument("Ordinary COPY is not a FILL definition");
      const auto oldCount = catalog->getExtendedIndexEntries(transaction).size();
      neug::binder::Binder binder(&context);
      binder.bind(*parsed[0]);
      if (catalog->getExtendedIndexEntries(transaction).size() <= oldCount)
        throw std::invalid_argument("FILL bound without registering an index");
    }
    Reads declared;
    const auto& properties = field(input, "properties");
    if (!properties.IsNull() && !properties.IsArray())
      throw std::invalid_argument("properties must be an array");
    const auto& relations = field(input, "relations");
    if (!relations.IsNull() && !relations.IsArray())
      throw std::invalid_argument("relations must be an array");
    std::set<std::pair<std::string, std::string>> expected;
    if (properties.IsArray())
      for (const auto& property : properties.GetArray()) {
        const auto table = string(field(property, "table"));
        const auto name = string(field(property, "property"));
        if (table.empty() || name.empty())
          throw std::invalid_argument("Physical table and property names must be nonempty");
        expected.emplace(table, name);
      }
    if (relations.IsArray())
      for (const auto& relation : relations.GetArray()) expected.emplace(string(relation), "");
    if (expected.empty())
      throw std::invalid_argument("Declare at least one physical property or relationship");
    std::set<std::pair<std::string, std::string>> matchedExpected;
    for (auto* entry : catalog->getExtendedIndexEntries(transaction)) {
      if (previous.contains(entry->getName())) continue;
      candidate.entries.push_back(entry->getName());
      const auto& info = entry->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
      for (const auto& column : info.getTargetColumns())
        candidate.ownedReads.emplace(entry->getTableID(), column);
      if (info.getFillType() == neug::catalog::FillEntryType::REL)
        candidate.ownedReads.emplace(entry->getTableID(), "");
      for (const auto& [table, property] : expected) {
        if (table != info.getTableName()) continue;
        if (property.empty()) {
          if (info.getFillType() != neug::catalog::FillEntryType::REL) continue;
        } else if (std::find(info.getTargetColumns().begin(),
                             info.getTargetColumns().end(), property) ==
                   info.getTargetColumns().end()) continue;
        declared.emplace(entry->getTableID(), property);
        matchedExpected.emplace(table, property);
      }
    }
    // Validate every claimed physical object against freshly registered FILL
    // metadata, preventing arbitrary schema columns from certifying a candidate.
    if (matchedExpected != expected)
      throw std::invalid_argument("Physical mapping is not owned by this candidate's FILL definitions");
    for (const auto& read : declared)
      if (previousOwnership.contains(read))
        throw std::invalid_argument("Ambiguous physical ownership: another candidate already owns this read");
    for (const auto& read : candidate.ownedReads)
      if (previousClaims.contains(read))
        throw std::invalid_argument("Ambiguous physical ownership: this FILL also owns another candidate's claimed read");
    candidate.physicalReads = std::move(declared);
    // READY is simulated only inside this isolated, nonpersistent compiler
    // catalog. No graph storage exists, so these entries cannot be executed.
    for (const auto& name : candidate.entries) catalog->markExtendedIndexReady(name);
    candidate.registered = true;
  } catch (const std::exception& error) {
    candidate.error = error.what();
    // A candidate can have multiple physical branches. None may survive a
    // failed branch, otherwise another query could falsely certify half a view.
    for (const auto* entry : catalog->getExtendedIndexEntries(transaction))
      if (!previous.contains(entry->getName()))
        catalog->dropExtendedIndex(transaction, entry->getTableID(), entry->getName());
    candidate.entries.clear();
    candidate.physicalReads.clear();
    candidate.ownedReads.clear();
  }
}

std::unique_ptr<neug::main::PreparedStatement> prepare(Context& context,
    const std::string& cypher, const Context::ParameterTypes& types, bool allowPropertyUpdates = false) {
  auto prepared = context.prepare(cypher, types);
  if (!prepared->isSuccess()) throw std::runtime_error(prepared->getErrorMessage());
  if ((!prepared->isReadOnly() && !(allowPropertyUpdates && prepared->independentTerminalPropertySet)) ||
      !prepared->logicalPlan || prepared->logicalPlan->isEmpty())
    throw std::runtime_error("Expected a nonempty read-only prepared logical plan");
  return prepared;
}

Context::ParameterTypes parameterTypes(const J& query, Context& context) {
  Context::ParameterTypes result;
  const auto& declarations = field(query, "parameter_types");
  if (!declarations.IsNull() && !declarations.IsObject())
    throw std::invalid_argument("parameter_types must be an object");
  if (declarations.IsObject())
    for (auto it = declarations.MemberBegin(); it != declarations.MemberEnd(); ++it) {
      const auto name = string(it->name), type = string(it->value);
      if (name.empty() || result.contains(name))
        throw std::invalid_argument("Parameter declarations must have unique nonempty names");
      result.emplace(name, type == "ANY" ? neug::common::LogicalType::ANY()
          : neug::common::LogicalType::convertFromString(type, &context));
    }
  return result;
}

void checkParameters(const J& query, neug::main::PreparedStatement& baseline,
                     neug::main::PreparedStatement& rewritten, Context& context) {
  const auto& declared = field(query, "parameter_types");
  if (!declared.IsNull() && !declared.IsObject())
    throw std::invalid_argument("parameter_types must be an object");
  auto before = baseline.getParameterMap();
  auto after = rewritten.getParameterMap();
  if (before.size() != after.size())
    throw std::runtime_error("Rewrite changed parameter count");
  for (const auto& [name, value] : before)
    if (!after.contains(name) || value->getDataType() != after.at(name)->getDataType())
      throw std::runtime_error("Rewrite changed parameter type: " + name);
  if (declared.IsObject())
    for (auto it = declared.MemberBegin(); it != declared.MemberEnd(); ++it) {
      const auto name = string(it->name);
      const auto declaration = string(it->value);
      // ANY explicitly retains an unresolved public parameter contract.
      const auto type = declaration == "ANY" ? neug::common::LogicalType::ANY()
          : neug::common::LogicalType::convertFromString(declaration, &context);
      if (!before.contains(name) || before.at(name)->getDataType() != type)
        throw std::runtime_error("Bound parameter type differs from the runtime type declaration: " + name);
    }
}

int check(const std::string& schemaPath, const std::string& inputPath,
          const std::string& outputPath) {
  rapidjson::Document input;
  const auto contents = readFile(inputPath);
  input.Parse(contents.data(), contents.size());
  if (input.HasParseError() || !input.IsObject())
    throw std::invalid_argument("Input must be a JSON object");
  const auto& definitions = field(input, "candidates");
  const auto& queries = field(input, "queries");
  if (!definitions.IsArray() || !queries.IsArray())
    throw std::invalid_argument("candidates and queries must be arrays");
  std::set<std::string> ids;
  for (const auto& candidate : definitions.GetArray()) {
    const auto id = string(field(candidate, "id"));
    if (id.empty() || !ids.insert(id).second)
      throw std::invalid_argument("Candidate IDs must be nonempty and unique");
  }
  ids.clear();
  for (const auto& query : queries.GetArray()) {
    const auto id = string(field(query, "id"));
    if (id.empty() || !ids.insert(id).second)
      throw std::invalid_argument("Query IDs must be nonempty and unique");
  }
  Json json;
  json.put(json.root, "format_version", uint64_t(1));
  json.put(json.root, "compile_only", true);
  json.put(json.root, "executes_queries", false);
  json.put(json.root, "executes_fills", false);
  json.put(json.root, "simulates_ready", true);
  json.put(json.root, "opens_database", false);
  json.put(json.root, "raw_candidate_count", uint64_t(definitions.Size()));
  json.put(json.root, "discovery_input", std::string("original_query_and_registered_fill_catalog"));
  json.put(json.root, "catalog_scope", std::string("all_successfully_registered_candidates"));
  json.put(json.root, "coverage_scope", std::string("selected_production_plan_for_each_supplied_original_query"));
  json.put(json.root, "contract_source", std::string("GResultSchema_alias_contract"));
  json.put(json.root, "read_evidence", std::string("typed_logical_property_access_including_late_fetch"));
  json.put(json.root, "parameter_binding_mode", std::string("runtime_type_declarations_without_values"));
  J environment(rapidjson::kObjectType);
  bool restricted = false;
  for (const auto* key : {"NEUG_DISABLE_INDEX_REWRITE", "NEUG_INDEX_REWRITE_ALLOW_TARGETS"}) {
    const auto* value = std::getenv(key);
    json.put(environment, key, std::string(value ? value : ""));
    restricted |= value && (std::string(key) == "NEUG_DISABLE_INDEX_REWRITE"
                                ? std::string(value) == "1" : *value != '\0');
  }
  json.put(json.root, "environment", std::move(environment));
  if (restricted) {
    J candidates(rapidjson::kArrayType);
    for (const auto& definition : definitions.GetArray()) {
      J candidate(rapidjson::kObjectType);
      json.put(candidate, "id", string(field(definition, "id")));
      json.put(candidate, "registered", false);
      json.put(candidate, "covered", false);
      json.put(candidate, "failure_stage", std::string("environment"));
      candidates.PushBack(candidate, json.root.GetAllocator());
    }
    json.put(json.root, "candidates", std::move(candidates));
    json.put(json.root, "queries", J(rapidjson::kArrayType));
    json.put(json.root, "registered_candidate_count", uint64_t(0));
    json.put(json.root, "covered_candidate_count", uint64_t(0));
    json.put(json.root, "all_candidates_covered", false);
    json.put(json.root, "complete", false);
    json.put(json.root, "failure_stage", std::string("environment"));
    json.put(json.root, "error", std::string("Rewrite disabling/allowlist environment prevents an unrestricted production discovery check"));
    json.save(outputPath);
    return 1;
  }
  const auto schema = YAML::LoadFile(schemaPath);
  Metadata baselineMetadata, indexMetadata;
  baselineMetadata.updateSchema(schema);
  indexMetadata.updateSchema(schema);
  Context baseline(&baselineMetadata), context(&indexMetadata);
  std::vector<Candidate> candidates;
  Reads claimed, owned;
  std::vector<std::string> catalogCandidateIds;
  for (const auto& definition : definitions.GetArray()) {
    Candidate candidate;
    candidate.id = string(field(definition, "id"));
    registerCandidate(definition, candidate, context, claimed, owned);
    if (candidate.registered) {
      claimed.insert(candidate.physicalReads.begin(), candidate.physicalReads.end());
      owned.insert(candidate.ownedReads.begin(), candidate.ownedReads.end());
      catalogCandidateIds.push_back(candidate.id);
    }
    candidates.push_back(std::move(candidate));
  }
  // Cost selection requires the same statistics snapshot as the production
  // preparation path. Keep this optional for schema-only semantic audits.
  if (!field(input, "stats_path").IsNull()) {
    const auto path = string(field(input, "stats_path"));
    const auto statistics = readFile(path);
    baselineMetadata.updateStats(statistics);
    indexMetadata.updateStats(statistics);
    json.put(json.root, "stats_path", path);
  }
  json.put(json.root, "catalog_candidate_ids", json.strings(catalogCandidateIds));
  J results(rapidjson::kArrayType);
  for (const auto& query : queries.GetArray()) {
    const auto id = string(field(query, "id"));
    J result(rapidjson::kObjectType);
    json.put(result, "id", id);
    bool success = false;
    std::string stage = "plan";
    try {
      const auto cypher = string(field(query, "cypher"));
      const auto& updateOption = field(query, "allow_property_updates");
      if (!updateOption.IsNull() && !updateOption.IsBool())
        throw std::invalid_argument("allow_property_updates must be boolean");
      const bool allowPropertyUpdates = updateOption.IsBool() && updateOption.GetBool();
      requireReadQuery(cypher, allowPropertyUpdates);
      stage = "parameter_contract";
      const auto declaredTypes = parameterTypes(query, baseline);
      stage = "plan";
      std::unique_ptr<neug::main::PreparedStatement> original, rewritten;
      {
        neug::binder::BoundRewriteTrace trace;
        original = prepare(baseline, cypher, declaredTypes, allowPropertyUpdates);
        json.put(result, "baseline_bound_rewrite_trace", json.parsed(trace.toJson()));
      }
      {
        neug::binder::BoundRewriteTrace trace;
        rewritten = prepare(context, cypher, declaredTypes, allowPropertyUpdates);
        json.put(result, "bound_rewrite_trace", json.parsed(trace.toJson()));
      }
      json.put(result, "baseline_structured_logical_plan", json.parsed(neug::binder::structuredLogicalPlanJson(
          *original->logicalPlan->getLastOperator(), baseline)));
      json.put(result, "structured_logical_plan", json.parsed(neug::binder::structuredLogicalPlanJson(
          *rewritten->logicalPlan->getLastOperator(), context)));
      json.put(result, "planned", true);
      json.put(result, "logical_plan", rewritten->logicalPlan->toString());
      json.put(result, "has_property_updates", rewritten->logicalPlan->hasUpdate());
      if (!rewritten->propertyUpdateReadPrefixProof.empty())
        json.put(result, "property_update_read_prefix_proof", json.parsed(rewritten->propertyUpdateReadPrefixProof));
      json.put(result, "execution_cost", json.parsed(neug::planner::executionCostJson(
          neug::planner::estimateExecutionCost(*rewritten->logicalPlan, &context,
              {allowPropertyUpdates, rewritten->independentTerminalPropertySet}))));
      json.put(result, "baseline_execution_cost", json.parsed(neug::planner::executionCostJson(
          neug::planner::estimateExecutionCost(*original->logicalPlan, &baseline,
              {allowPropertyUpdates, original->independentTerminalPropertySet}))));
      json.put(result, "logical_plan_stage", std::string("execution_preparation"));
      json.put(result, "cardinality", uint64_t(rewritten->logicalPlan->getCardinality()));
      json.put(result, "baseline_cardinality", uint64_t(original->logicalPlan->getCardinality()));
      J search(rapidjson::kObjectType);
      json.put(search, "scope", std::string(allowPropertyUpdates
          ? "certified_terminal_set_read_prefixes_and_original" : "v4_match_prefixes_and_legacy_route"));
      json.put(search, "compared", rewritten->indexRewriteCostCompared);
      json.put(search, "complete", rewritten->indexRewriteSearchComplete);
      json.put(search, "alternatives", rewritten->indexRewriteAlternatives);
      json.put(search, "failures", rewritten->indexRewriteSearchFailures);
      json.put(search, "selected_work", rewritten->indexRewriteSelectedWork);
      json.put(search, "original_work", rewritten->indexRewriteOriginalWork);
      json.put(result, "index_rewrite_search", std::move(search));
      const auto originalContract = outputContract(*original);
      const auto rewrittenContract = outputContract(*rewritten);
      json.put(result, "baseline_columns", contractJson(json, originalContract));
      json.put(result, "columns", contractJson(json, rewrittenContract));
      Reads originalReads, rewrittenReads, originalSemanticReads,
          rewrittenSemanticReads, introduced;
      RuntimeParameters originalParameters, rewrittenParameters;
      collectReads(*original->logicalPlan->getLastOperator(), baseline,
                   originalReads, originalSemanticReads, originalParameters);
      collectReads(*rewritten->logicalPlan->getLastOperator(), context,
                   rewrittenReads, rewrittenSemanticReads, rewrittenParameters);
      std::set_difference(rewrittenSemanticReads.begin(), rewrittenSemanticReads.end(),
                          originalSemanticReads.begin(), originalSemanticReads.end(),
                          std::inserter(introduced, introduced.end()));
      json.put(result, "baseline_reads", readsJson(json, originalReads, baseline));
      json.put(result, "reads", readsJson(json, rewrittenReads, context));
      json.put(result, "baseline_semantic_reads", readsJson(json, originalSemanticReads, baseline));
      json.put(result, "semantic_reads", readsJson(json, rewrittenSemanticReads, context));
      json.put(result, "introduced_reads", readsJson(json, introduced, context));
      json.put(result, "baseline_runtime_parameters", parametersJson(json, originalParameters));
      json.put(result, "runtime_parameters", parametersJson(json, rewrittenParameters));
      stage = "parameter_contract";
      J parameters(rapidjson::kObjectType);
      for (const auto& [name, value] : rewritten->getParameterMap())
        json.put(parameters, name.c_str(), value->getDataType().toString());
      json.put(result, "inferred_parameter_types", std::move(parameters));
      checkParameters(query, *original, *rewritten, context);
      stage = "output_contract";
      if (originalContract != rewrittenContract)
        throw std::runtime_error("Automatic rewrite changed output names, order or types");
      json.put(result, "output_contract_preserved", true);
      stage = "no_index_read";
      std::vector<std::string> matched;
      for (auto& candidate : candidates) {
        if (!candidate.registered) continue;
        if (std::any_of(candidate.physicalReads.begin(), candidate.physicalReads.end(),
                        [&](const auto& read) { return introduced.contains(read); })) {
          matched.push_back(candidate.id);
        }
      }
      json.put(result, "candidate_ids", json.strings(matched));
      json.put(result, "requires", json.strings(matched));
      json.put(result, "catalog_candidate_ids", json.strings(catalogCandidateIds));
      if (matched.empty())
        throw std::runtime_error("Prepared original query did not introduce any registered candidate read");
      for (auto& candidate : candidates)
        if (std::find(matched.begin(), matched.end(), candidate.id) != matched.end()) {
          candidate.witnesses.push_back(id);
          candidate.witnessRequires.push_back(matched);
        }
      success = true;
    } catch (const std::exception& error) {
      if (!result.HasMember("planned")) json.put(result, "planned", false);
      json.put(result, "failure_stage", stage);
      json.put(result, "error", std::string(error.what()));
    }
    json.put(result, "automatic_rewrite_success", success);
    results.PushBack(result, json.root.GetAllocator());
  }
  J reports(rapidjson::kArrayType);
  uint64_t registered = 0, covered = 0;
  for (const auto& candidate : candidates) {
    J report(rapidjson::kObjectType);
    json.put(report, "id", candidate.id);
    json.put(report, "registered", candidate.registered);
    json.put(report, "index_entries", json.strings(candidate.entries));
    json.put(report, "physical_reads", readsJson(json, candidate.physicalReads, context));
    json.put(report, "witness_queries", json.strings(candidate.witnesses));
    J witnessContexts(rapidjson::kArrayType);
    for (size_t i = 0; i < candidate.witnesses.size(); ++i) {
      J witness(rapidjson::kObjectType);
      json.put(witness, "query_id", candidate.witnesses[i]);
      json.put(witness, "requires", json.strings(candidate.witnessRequires[i]));
      json.put(witness, "catalog_candidate_ids", json.strings(catalogCandidateIds));
      witnessContexts.PushBack(witness, json.root.GetAllocator());
    }
    json.put(report, "witness_contexts", std::move(witnessContexts));
    json.put(report, "covered", !candidate.witnesses.empty());
    registered += candidate.registered;
    covered += !candidate.witnesses.empty();
    if (!candidate.registered) {
      json.put(report, "failure_stage", std::string("register"));
      json.put(report, "error", candidate.error);
    } else if (candidate.witnesses.empty()) {
      json.put(report, "failure_stage", std::string("no_witness"));
      json.put(report, "error", std::string("No supplied original query produced a valid automatic-read witness; inspect query failure stages"));
    }
    reports.PushBack(report, json.root.GetAllocator());
  }
  json.put(json.root, "registered_candidate_count", registered);
  json.put(json.root, "covered_candidate_count", covered);
  json.put(json.root, "all_candidates_covered", covered == definitions.Size());
  json.put(json.root, "candidates", std::move(reports));
  json.put(json.root, "queries", std::move(results));
  json.put(json.root, "complete", true);
  json.save(outputPath);
  return 0;
}
}  // namespace

int main(int argc, char** argv) {
  std::map<std::string, std::string> options;
  bool compileOnly = false;
  for (int i = 1; i < argc; ++i) {
    const std::string option = argv[i];
    if (option == "--compile-only") compileOnly = true;
    else if ((option == "--schema" || option == "--input" || option == "--output") && i + 1 < argc)
      options[option] = argv[++i];
    else {
      std::cerr << "Unknown or incomplete argument: " << option << '\n';
      return 2;
    }
  }
  if (!compileOnly || options.size() != 3) {
    std::cerr << "Usage: check_index_rewrites --compile-only --schema SCHEMA.yaml --input INPUT.json --output OUTPUT.json\n";
    return 2;
  }
  try {
    return check(options.at("--schema"), options.at("--input"), options.at("--output"));
  } catch (const std::exception& error) {
    std::cerr << "check_index_rewrites: " << error.what() << '\n';
    return 1;
  }
}
