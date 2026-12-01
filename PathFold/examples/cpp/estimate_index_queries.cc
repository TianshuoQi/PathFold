/** Copyright 2026 The PathFold Authors.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy at http://www.apache.org/licenses/LICENSE-2.0
 */
#include <rapidjson/document.h>
#include <rapidjson/istreamwrapper.h>
#include <rapidjson/ostreamwrapper.h>
#include <rapidjson/prettywriter.h>
#include <rapidjson/stringbuffer.h>
#include <rapidjson/writer.h>
#include <google/protobuf/util/json_util.h>
#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iostream>
#include <limits>
#include <map>
#include <optional>
#include <openssl/sha.h>
#include <set>
#include <sstream>

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/binder/expression/subquery_expression.h"
#include "neug/compiler/binder/expression_visitor.h"
#include "neug/compiler/binder/query/bound_regular_query.h"
#include "neug/compiler/binder/query/reading_clause/bound_match_clause.h"
#include "neug/compiler/binder/query/reading_clause/bound_unwind_clause.h"
#include "neug/compiler/binder/query/updating_clause/bound_set_clause.h"
#include "neug/compiler/binder/rewriter/computation_prefix_rewriter.h"
#include "neug/compiler/catalog/catalog.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/common/types/value/value.h"
#include "neug/compiler/common/string_utils.h"
#include "neug/compiler/main/client_context.h"
#include "neug/compiler/main/metadata_manager.h"
#include "neug/compiler/gopt/g_alias_manager.h"
#include "neug/compiler/gopt/g_physical_convertor.h"
#include "neug/compiler/gopt/g_result_schema.h"
#include "neug/compiler/parser/parser.h"
#include "neug/compiler/parser/copy.h"
#include "neug/compiler/planner/operator/logical_plan.h"
#include "neug/compiler/planner/execution_cost.h"
#include "neug/compiler/planner/planner.h"
#include "neug/compiler/optimizer/optimizer.h"
#include "neug/main/neug_db.h"
#include "statistics_collection_options.h"
#include "neug/storages/graph/property_graph.h"
#include "neug/execution/execute/plan_parser.h"
#include "neug/execution/utils/pb_parse_utils.h"

namespace {
using V = rapidjson::Value;
const V& field(const V& value, const char* name) {
  static const V absent;
  if (!value.IsObject())
    return absent;
  auto member = value.FindMember(name);
  return member == value.MemberEnd() ? absent : member->value;
}
std::string str(const V& value) {
  if (!value.IsString())
    throw std::invalid_argument("Expected a JSON string");
  return {value.GetString(), value.GetStringLength()};
}
std::string sha256(const std::string& value) {
  unsigned char digest[SHA256_DIGEST_LENGTH];
  SHA256(reinterpret_cast<const unsigned char*>(value.data()), value.size(), digest);
  std::string result;
  for (const auto byte : digest) {
    result += "0123456789abcdef"[byte >> 4];
    result += "0123456789abcdef"[byte & 15];
  }
  return result;
}

std::optional<neug::DegreeStatisticsLimits> sourceStatisticsLimits(const V& input) {
  const auto limits = neug::tools::statisticsCollectionLimits(input);
  if (!limits) return std::nullopt;
  std::set<std::string> names;
  // Explicit collection budgets apply only to an empty-query source export.
  // In particular, stats_path would otherwise replace the just-collected data.
  static const std::set<std::string> allowed = {"database_path", "queries",
      "schema_output", "stats_output", "statistics_collection_limits", "checkpoint_every",
      "include_statistics_output"};
  names.clear();
  for (auto member = input.MemberBegin(); member != input.MemberEnd(); ++member) {
    const auto name = str(member->name);
    if (!names.insert(name).second)
      throw std::invalid_argument("Duplicate source-statistics export field: " + name);
    if (!allowed.contains(name))
      throw std::invalid_argument("statistics_collection_limits requires source-only export; forbidden field: " + name);
  }
  if (!field(input, "database_path").IsString() || str(input["database_path"]).empty() ||
      !field(input, "queries").IsArray() || !input["queries"].Empty())
    throw std::invalid_argument("statistics_collection_limits requires database_path and empty queries");
  for (const auto* output : {"schema_output", "stats_output"})
    if (input.HasMember(output) && (!input[output].IsString() || str(input[output]).empty()))
      throw std::invalid_argument(std::string("Source-statistics ") + output + " must be a nonempty path");
  return limits;
}

std::string read(const std::string& path) {
  std::ifstream input(path);
  if (!input)
    throw std::invalid_argument("Cannot read " + path);
  std::ostringstream text;
  text << input.rdbuf();
  return text.str();
}
void write(const std::string& path, const std::string& text) {
  std::ofstream output(path);
  if (!output)
    throw std::invalid_argument("Cannot write " + path);
  output << text;
  if (!output)
    throw std::runtime_error("Failed to write " + path);
}
struct Json {
  rapidjson::Document root;
  V text(const std::string& value) {
    return V(value.data(), value.size(), root.GetAllocator());
  }
  void put(V& object, const char* name, const std::string& value) {
    object.AddMember(text(name), text(value), root.GetAllocator());
  }
  void put(V& object, const char* name, bool value) {
    object.AddMember(text(name), V(value), root.GetAllocator());
  }
  void put(V& object, const char* name, uint64_t value) {
    object.AddMember(text(name), V(value), root.GetAllocator());
  }
  void put(V& object, const char* name, V value) {
    object.AddMember(text(name), value, root.GetAllocator());
  }
  V copy(const V& value) {
    V result;
    result.CopyFrom(value, root.GetAllocator());
    return result;
  }
  void save(const std::string& path) {
    const auto temporary = path + ".tmp";
    std::ofstream output(temporary);
    if (!output)
      throw std::invalid_argument("Cannot write " + temporary);
    rapidjson::OStreamWrapper wrapper(output);
    rapidjson::PrettyWriter<rapidjson::OStreamWrapper> writer(wrapper);
    root.Accept(writer);
    output << '\n';
    output.flush();
    if (!output)
      throw std::runtime_error("Failed to write " + temporary);
    output.close();
    if (!output)
      throw std::runtime_error("Failed to close " + temporary);
    // The previous complete JSON remains readable if planning or writing is
    // interrupted. A same-directory rename publishes the next checkpoint.
    std::filesystem::rename(temporary, path);
  }
};

YAML::Node propertyType(const std::string& type) {
  static const std::map<std::string, std::string> primitive = {
      {"DOUBLE", "DT_DOUBLE"},
      {"FLOAT", "DT_FLOAT"},
      {"INT64", "DT_SIGNED_INT64"},
      {"INT32", "DT_SIGNED_INT32"},
      {"UINT64", "DT_UNSIGNED_INT64"},
      {"UINT32", "DT_UNSIGNED_INT32"},
      {"BOOL", "DT_BOOL"},
      {"BOOLEAN", "DT_BOOL"}};
  YAML::Node out;
  if (auto it = primitive.find(type); it != primitive.end())
    out["primitive_type"] = it->second;
  else if (type == "STRING")
    out["string"]["var_char"]["max_length"] = 65536;
  else
    throw std::invalid_argument("Unsupported temporary catalog type: " + type);
  return out;
}

void addCatalogProperties(YAML::Node& schema, const V& input) {
  const auto& properties = field(input, "catalog_properties");
  if (properties.IsNull())
    return;
  if (!properties.IsArray())
    throw std::invalid_argument("catalog_properties must be an array");
  std::set<std::pair<std::string, std::string>> declarations;
  for (const auto& property : properties.GetArray()) {
    const auto relation = str(field(property, "relationship_type"));
    const auto name = str(field(property, "property"));
    const auto type = str(field(property, "type"));
    if (relation.empty() || name.empty() ||
        !declarations.emplace(relation, name).second)
      throw std::invalid_argument(
          "Invalid/duplicate temporary catalog property");
    auto typeNode = propertyType(type);
    bool found = false;
    for (auto edge : schema["schema"]["edge_types"]) {
      if (edge["type_name"].as<std::string>() != relation)
        continue;
      found = true;
      uint64_t nextId = 0;
      bool exists = false;
      for (const auto& old : edge["properties"]) {
        const auto id = old["property_id"].as<uint64_t>();
        if (id == std::numeric_limits<uint64_t>::max())
          throw std::invalid_argument("Catalog property ID space exhausted");
        nextId = std::max(nextId, id + 1);
        if (old["property_name"].as<std::string>() == name) {
          if (YAML::Dump(old["property_type"]) != YAML::Dump(typeNode))
            throw std::invalid_argument(
                "Existing property type differs: " + relation + "." + name);
          exists = true;
        }
      }
      if (!exists) {
        YAML::Node added;
        added["property_id"] = nextId;
        added["property_name"] = name;
        added["property_type"] = typeNode;
        edge["properties"].push_back(added);
      }
    }
    if (!found)
      throw std::invalid_argument("Unknown relationship type: " + relation);
  }
}

void bindParameters(neug::binder::Binder& binder,
                    neug::main::ClientContext& context, const V& query) {
  const auto& types = field(query, "parameter_types");
  if (!types.IsNull() && !types.IsObject())
    throw std::invalid_argument("parameter_types must be an object");
  std::unordered_map<std::string, std::shared_ptr<neug::common::Value>> values;
  if (types.IsObject())
    for (auto it = types.MemberBegin(); it != types.MemberEnd(); ++it) {
      auto type = neug::common::LogicalType::convertFromString(str(it->value),
                                                               &context);
      values.emplace(str(it->name),
                     std::make_shared<neug::common::Value>(
                         neug::common::Value::createNullValue(type)));
    }
  binder.setInputParameters(std::move(values));
}

// Explicit plan costing may use a materialized column's definition to derive
// cardinalities from source statistics. Registering that definition is not a
// rewrite search: the query already names its chosen columns/relationships.
// This catalog has no storage or persistent directory, and binding never
// executes the materialization. The estimator process disables implicit
// rewriting before binding either these definitions or any input query.
std::vector<std::string> registerCatalogFills(const V& input,
                                             neug::main::MetadataManager& metadata) {
  const auto& fills = field(input, "catalog_fills");
  if (fills.IsNull())
    return {};
  if (!fills.IsArray())
    throw std::invalid_argument("catalog_fills must be an array");
  neug::main::ClientContext context(&metadata);
  auto* catalog = context.getCatalog();
  auto* transaction = context.getTransaction();
  if (!catalog->getCatalogDirectory().empty())
    throw std::logic_error("Costing catalog must not have a persistent directory");
  std::set<std::string> definitions;
  for (size_t position = 0; position < fills.Size(); ++position) {
    std::string definition;
    try {
      definition = str(fills[position]);
      if (!definitions.insert(definition).second)
        throw std::invalid_argument("Duplicate catalog_fills definition");
      auto parsed = neug::parser::Parser::parseQuery(definition);
      if (parsed.size() != 1 || parsed[0]->getStatementType() !=
                                    neug::common::StatementType::COPY_FROM)
        throw std::invalid_argument("Each catalog_fills item must be one FILL statement");
      const auto& copy = parsed[0]->cast<neug::parser::CopyFrom>();
      if (!copy.createIndex() || copy.getFillSourceQuery().empty())
        throw std::invalid_argument("Ordinary COPY is not a catalog FILL definition");
      const auto previous = catalog->getExtendedIndexEntries(transaction).size();
      neug::binder::Binder binder(&context);
      binder.bind(*parsed[0]);
      if (catalog->getExtendedIndexEntries(transaction).size() <= previous)
        throw std::invalid_argument("Catalog FILL did not register a new definition");
    } catch (const std::exception& error) {
      throw std::invalid_argument("catalog_fills[" + std::to_string(position) +
          "] (item " + std::to_string(position + 1) + "): " + error.what() +
          "\nDefinition: " + definition);
    }
  }
  std::vector<std::string> entries;
  for (const auto* entry : catalog->getExtendedIndexEntries(transaction)) {
    catalog->markExtendedIndexReady(entry->getName());
    entries.push_back(entry->getName());
  }
  std::sort(entries.begin(), entries.end());
  return entries;
}

void requireEstimableQuery(const neug::binder::BoundRegularQuery& query,
                           bool allowPropertyUpdates) {
  const auto checkPart = [allowPropertyUpdates](const neug::binder::NormalizedQueryPart& part) {
    if (part.hasUpdatingClause() && !allowPropertyUpdates)
      throw std::invalid_argument(
          "Expected a read-only query; updating clauses are not estimated");
    for (uint32_t i = 0; i < part.getNumUpdatingClause(); ++i) {
      const auto* clause = part.getUpdatingClause(i);
      if (clause->getClauseType() != neug::common::ClauseType::SET)
        throw std::invalid_argument(
            "Metadata update estimation supports only scalar property SET");
      for (const auto& info : clause->constCast<neug::binder::BoundSetClause>().getInfos())
        if (info.updatePk)
          throw std::invalid_argument(
              "Metadata update estimation does not support primary-key changes");
    }
  };
  const auto checkSingle =
      [&](const neug::binder::NormalizedSingleQuery& single) {
        for (uint64_t i = 0; i < single.getNumQueryParts(); ++i)
          checkPart(*single.getQueryPart(i));
      };
  for (const auto& part : query.getPreQueryPart())
    checkPart(part);
  for (uint64_t i = 0; i < query.getNumSingleQueries(); ++i)
    checkSingle(*query.getSingleQuery(i));
  if (const auto* post = query.getPostSingleQuery())
    checkSingle(*post);
}

// Visit the bound source, including scoped EXISTS and recursive predicates.
// Graph-valued bindings are identities in a FILL source: carrying a node or
// counting a relationship does not read every property of its schema.
std::vector<std::shared_ptr<neug::binder::Expression>> sourceProperties(
    const neug::binder::BoundRegularQuery& source) {
  using namespace neug;
  using namespace neug::binder;
  std::vector<std::shared_ptr<Expression>> properties;
  std::set<const Expression*> visited;
  std::function<void(const std::shared_ptr<Expression>&)> expression;
  const auto graph = [&](const QueryGraphCollection& collection) {
    for (const auto& rel : collection.getQueryRels()) {
      if (!rel->isRecursive()) continue;
      const auto info = rel->getRecursiveInfo();
      if (!info || !info->bindData)
        throw std::invalid_argument("Unknown recursive FILL property dependencies");
      expression(info->nodePredicate);
      expression(info->relPredicate);
      expression(info->bindData->weightPropertyExpr);
      for (const auto& value : info->nodeProjectionList) expression(value);
      for (const auto& value : info->relProjectionList) expression(value);
    }
  };
  expression = [&](const auto& value) {
    if (!value || !visited.insert(value.get()).second) return;
    if (value->expressionType == neug::common::ExpressionType::PROPERTY) {
      if (!value->template constCast<PropertyExpression>().isInternalID())
        properties.push_back(value);
      return;
    }
    if (value->expressionType == neug::common::ExpressionType::PATTERN) return;
    if (value->expressionType == neug::common::ExpressionType::GRAPH ||
        value->expressionType == neug::common::ExpressionType::LAMBDA)
      throw std::invalid_argument("Unknown FILL expression property dependencies");
    if (value->expressionType == neug::common::ExpressionType::SUBQUERY)
      graph(*value->template constCast<SubqueryExpression>().getQueryGraphCollection());
    for (const auto& child : ExpressionChildrenCollector::collectChildren(*value))
      expression(child);
  };
  const auto part = [&](const NormalizedQueryPart& item) {
    if (item.hasUpdatingClause())
      throw std::invalid_argument("FILL source property analysis requires a read query");
    for (uint32_t i = 0; i < item.getNumReadingClause(); ++i) {
      const auto* clause = item.getReadingClause(i);
      if (clause->getClauseType() == neug::common::ClauseType::MATCH)
        graph(*clause->constCast<BoundMatchClause>().getQueryGraphCollection());
      else if (clause->getClauseType() == neug::common::ClauseType::UNWIND)
        expression(clause->constCast<BoundUnwindClause>().getInExpr());
      else
        throw std::invalid_argument("Unknown FILL reading clause property dependencies");
      expression(clause->getPredicate());
    }
    if (item.hasProjectionBody()) {
      for (const auto& value : item.getProjectionBody()->getProjectionExpressions()) expression(value);
      for (const auto& value : item.getProjectionBody()->getOrderByExpressions()) expression(value);
    }
    if (item.hasProjectionBodyPredicate()) expression(item.getProjectionBodyPredicate());
  };
  const auto single = [&](const NormalizedSingleQuery& item) {
    for (uint32_t i = 0; i < item.getNumQueryParts(); ++i) part(*item.getQueryPart(i));
  };
  for (const auto& item : source.getPreQueryPart()) part(item);
  for (uint32_t i = 0; i < source.getNumSingleQueries(); ++i) single(*source.getSingleQuery(i));
  if (source.getPostSingleQuery()) single(*source.getPostSingleQuery());
  return properties;
}

V propertyMaintenanceDependencies(Json& json,
    const neug::binder::BoundRegularQuery& query, neug::main::ClientContext& context) {
  using namespace neug;
  using namespace neug::binder;
  using Access = std::pair<neug::common::table_id_t, std::string>;
  std::set<Access> writes;
  const auto part = [&](const NormalizedQueryPart& item) {
    for (uint32_t i = 0; i < item.getNumUpdatingClause(); ++i)
      for (const auto& info : item.getUpdatingClause(i)->constCast<BoundSetClause>().getInfos()) {
        const auto& column = info.column->constCast<PropertyExpression>();
        for (const auto table : info.pattern->constCast<NodeOrRelExpression>().getTableIDs())
          writes.emplace(table, column.getPropertyName());
      }
  };
  const auto single = [&](const NormalizedSingleQuery& item) {
    for (uint32_t i = 0; i < item.getNumQueryParts(); ++i) part(*item.getQueryPart(i));
  };
  for (const auto& item : query.getPreQueryPart()) part(item);
  for (uint32_t i = 0; i < query.getNumSingleQueries(); ++i) single(*query.getSingleQuery(i));
  if (query.getPostSingleQuery()) single(*query.getPostSingleQuery());
  V dependencies(rapidjson::kArrayType);
  if (writes.empty()) return dependencies;
  for (const auto* entry : context.getCatalog()->getExtendedIndexEntries(context.getTransaction())) {
    V record(rapidjson::kObjectType);
    json.put(record, "index_name", entry->getName());
    try {
      if (entry->getIndexType() != "FILL" || !entry->isLoaded())
        throw std::invalid_argument("Unknown catalog index property dependencies");
      const auto& info = entry->getAuxInfo().cast<catalog::FillIndexAuxInfo>();
      json.put(record, "target_table", info.getTableName());
      json.put(record, "source_query", info.getSourceQuery());
      V targets(rapidjson::kArrayType);
      for (const auto& column : info.getTargetColumns())
        targets.PushBack(json.text(column), json.root.GetAllocator());
      json.put(record, "target_columns", std::move(targets));
      if (info.getSourceQuery().empty())
        throw std::invalid_argument("Missing FILL source property dependency provenance");
      auto parsed = parser::Parser::parseQuery(info.getSourceQuery());
      if (parsed.size() != 1)
        throw std::invalid_argument("Expected one FILL source for property dependency analysis");
      Binder binder(&context);
      auto source = binder.bindForIndexEnumeration(*parsed[0]);
      const auto reads = sourceProperties(*source);
      bool dependent = false;
      for (const auto& [table, property] : writes) {
        dependent |= table == entry->getTableID() &&
            std::find(info.getTargetColumns().begin(), info.getTargetColumns().end(), property) !=
                info.getTargetColumns().end();
        for (const auto& read : reads) {
          const auto& value = read->constCast<PropertyExpression>();
          dependent |= neug::common::StringUtils::getUpper(value.getPropertyName()) ==
                           neug::common::StringUtils::getUpper(property) && value.hasProperty(table);
        }
      }
      if (!dependent) continue;
      json.put(record, "reason", std::string("source_reads_or_index_owns_updated_property"));
      json.put(record, "dependency_status", std::string("dependent"));
    } catch (const std::exception& error) {
      json.put(record, "reason", std::string(error.what()));
      json.put(record, "dependency_status", std::string("unknown"));
    }
    dependencies.PushBack(std::move(record), json.root.GetAllocator());
  }
  return dependencies;
}

V operatorTree(Json& json, const neug::planner::LogicalOperator& op) {
  V out(rapidjson::kObjectType);
  json.put(out, "type",
           neug::planner::LogicalOperatorUtils::logicalOperatorTypeToString(
               op.getOperatorType()));
  json.put(out, "cardinality", uint64_t(op.getCardinality()));
  json.put(out, "expressions", op.getExpressionsForPrinting());
  V children(rapidjson::kArrayType);
  for (const auto& child : op.getChildren())
    children.PushBack(operatorTree(json, *child), json.root.GetAllocator());
  json.put(out, "children", std::move(children));
  return out;
}

V protoJson(Json& json, const google::protobuf::Message& message) {
  std::string text;
  const auto status = google::protobuf::util::MessageToJsonString(message, &text);
  if (!status.ok())
    throw std::runtime_error("Cannot serialize physical plan: " + status.ToString());
  rapidjson::Document parsed;
  parsed.Parse(text.data(), text.size());
  if (parsed.HasParseError())
    throw std::runtime_error("Invalid physical protobuf JSON");
  return json.copy(parsed);
}

bool hasNestedPlan(const google::protobuf::Message& message) {
  std::vector<const google::protobuf::FieldDescriptor*> fields;
  const auto* reflection = message.GetReflection();
  reflection->ListFields(message, &fields);
  for (const auto* f : fields) {
    if (f->cpp_type() != google::protobuf::FieldDescriptor::CPPTYPE_MESSAGE)
      continue;
    if (f->message_type()->full_name() == "physical.PhysicalPlan")
      return true;
    const int size = f->is_repeated() ? reflection->FieldSize(message, f) : 1;
    for (int i = 0; i < size; ++i) {
      const auto& child = f->is_repeated()
          ? reflection->GetRepeatedMessage(message, f, i)
          : reflection->GetMessage(message, f);
      if (hasNestedPlan(child))
        return true;
    }
  }
  return false;
}

V physicalFeatures(Json& json, const neug::planner::LogicalPlan& plan,
                   neug::main::MetadataManager& metadata,
                   const neug::Schema& schema) {
  // Match GOptPlanner::compilePlan's empty-result short circuit as well as its
  // ordinary conversion path: an eliminated scan must not appear as work.
  auto physical = std::make_unique<::physical::PhysicalPlan>();
  if (!plan.emptyResult(plan.getLastOperator())) {
    auto aliases = std::make_shared<neug::gopt::GAliasManager>(plan);
    neug::gopt::GPhysicalConvertor converter(aliases, metadata.getCatalog());
    physical = converter.convert(plan);
  }
  neug::execution::PhysicalPlanBuildTrace trace;
  const auto pipeline = neug::execution::PlanParser::get().parse_execute_pipeline(
      schema, neug::execution::ContextMeta(), *physical, &trace);
  V out(rapidjson::kObjectType);
  json.put(out, "version", std::string("physical-build-trace-v1"));
  json.put(out, "source", std::string("successful_operator_builders"));
  json.put(out, "scope", std::string("top_level_pipeline"));
  json.put(out, "complete", trace.complete);
  json.put(out, "executes_queries", false);
  json.put(out, "runtime_capabilities_verified", false);
  json.put(out, "logical_source_mapping", std::string("unknown"));
  json.put(out, "node_count", uint64_t(trace.node_count));
  json.put(out, "physical_plan", protoJson(json, *physical));
  if (!pipeline)
    json.put(out, "error", pipeline.error().ToString());
  V operators(rapidjson::kArrayType);
  for (const auto& entry : trace.operators) {
    V chosen(rapidjson::kObjectType);
    json.put(chosen, "operator", entry.operator_name);
    V consumed(rapidjson::kArrayType);
    V kinds(rapidjson::kArrayType);
    bool nested = false;
    for (const int node : entry.consumed_nodes) {
      consumed.PushBack(uint64_t(node), json.root.GetAllocator());
      const auto& source = physical->plan(node);
      kinds.PushBack(int(source.opr().op_kind_case()), json.root.GetAllocator());
      nested |= hasNestedPlan(source);
    }
    json.put(chosen, "consumed_node_ids", std::move(consumed));
    json.put(chosen, "source_node_kinds", std::move(kinds));
    json.put(chosen, "has_opaque_nested_pipeline", nested);
    const auto slots = [&](const std::map<int, std::string>& columns) {
      V result(rapidjson::kArrayType);
      for (const auto& [slot, type] : columns) {
        V column(rapidjson::kObjectType);
        json.put(column, "slot", uint64_t(slot));
        json.put(column, "type", type);
        result.PushBack(column, json.root.GetAllocator());
      }
      return result;
    };
    json.put(chosen, "input_slots", slots(entry.input_slots));
    json.put(chosen, "output_slots", slots(entry.output_slots));
    V features(rapidjson::kObjectType);
    for (const int node : entry.consumed_nodes) {
      const auto& op = physical->plan(node).opr();
      if (op.has_scan()) {
        const auto& scan = op.scan();
        V domains(rapidjson::kArrayType);
        for (const auto label : neug::execution::parse_tables(scan.params()))
          domains.PushBack(json.text(schema.get_vertex_label_name(label)), json.root.GetAllocator());
        json.put(features, "scan_domains", std::move(domains));
        json.put(features, "has_scan_predicate", scan.params().has_predicate());
        json.put(features, "has_index_predicate", scan.has_idx_predicate());
      }
      if (op.has_project() && !features.HasMember("project_mappings")) {
        V expressions(rapidjson::kArrayType);
        for (const auto& mapping : op.project().mappings())
          expressions.PushBack(protoJson(json, mapping), json.root.GetAllocator());
        json.put(features, "project_mappings", std::move(expressions));
        json.put(features, "project_append", op.project().is_append());
      }
      if (op.has_limit() && op.limit().has_range()) {
        json.put(features, "lower", uint64_t(std::max<int64_t>(0, op.limit().range().lower())));
        json.put(features, "upper", uint64_t(std::max<int64_t>(0, op.limit().range().upper())));
      }
    }
    if (entry.operator_name == "FilteredNeighborPairCountOpr") {
      const auto& first = physical->plan(entry.consumed_nodes.front());
      const auto& edge = first.opr().edge();
      const bool incoming = edge.direction() == physical::EdgeExpand::IN;
      json.put(features, "adjacency_direction", std::string(incoming ? "incoming" : "outgoing"));
      json.put(features, "rollup", entry.consumed_nodes.size() == 7);
      json.put(features, "materializes_expanded_rows", false);
      json.put(features, "counter_updates", std::string("requires_stage_statistics"));
      const auto triplets = neug::execution::parse_label_triplets(first.meta_data(0));
      if (triplets.size() == 1) {
        const auto& label = triplets.front();
        json.put(features, "target_filter_domain", schema.get_vertex_label_name(
            incoming ? label.src_label : label.dst_label));
        json.put(features, "relationship_type", schema.get_edge_label_name(label.edge_label));
      }
    }
    if (entry.operator_name == "ProjectOrderByOprBeta" || entry.operator_name == "OrderByOpr") {
      for (const int node : entry.consumed_nodes) {
        const auto& op = physical->plan(node).opr();
        if (!op.has_order_by())
          continue;
        const auto& order = op.order_by();
        if (order.has_limit()) {
          json.put(features, "lower", uint64_t(std::max<int64_t>(0, order.limit().lower())));
          json.put(features, "upper", uint64_t(std::max<int64_t>(0, order.limit().upper())));
        }
        json.put(features, "sort_keys", uint64_t(order.pairs_size()));
        if (order.pairs_size()) {
          json.put(features, "first_sort_key", protoJson(json, order.pairs(0).key()));
          const auto tag = order.pairs(0).key().tag().id();
          const auto type = entry.output_slots.find(tag);
          if (type != entry.output_slots.end())
            json.put(features, "first_key_type", type->second);
        }
        json.put(features, "topn_dispatch", std::string("runtime_dependent"));
        json.put(features, "late_property_fetch", std::string("runtime_dependent"));
      }
    }
    json.put(chosen, "features", std::move(features));
    operators.PushBack(chosen, json.root.GetAllocator());
  }
  json.put(out, "operators", std::move(operators));
  return out;
}

int estimate(const std::string& inputPath, const std::string& outputPath) {
  rapidjson::Document input;
  const auto inputText = read(inputPath);
  input.Parse(inputText.data(), inputText.size());
  if (input.HasParseError() || !input.IsObject())
    throw std::invalid_argument("Input must be a JSON object");
  const auto& queries = field(input, "queries");
  if (!queries.IsArray())
    throw std::invalid_argument("queries must be an array");
  // Update costing is opt-in and operates exclusively on an in-memory
  // metadata catalog. Refuse a database input before opening it, even though
  // this executable never executes its prepared statements.
  if (!field(input, "database_path").IsNull()) {
    for (const auto& query : queries.GetArray()) {
      const auto& option = field(query, "allow_property_updates");
      if (!option.IsNull() && (!option.IsBool() || option.GetBool()))
        throw std::invalid_argument(
            "allow_property_updates requires metadata-only schema/stats inputs");
    }
  }
  // Validate the source-only contract before opening any database or output.
  const auto collectionLimits = sourceStatisticsLimits(input);
  uint64_t checkpointEvery = 1;
  const auto& checkpoint = field(input, "checkpoint_every");
  if (!checkpoint.IsNull()) {
    if (!checkpoint.IsUint64() || checkpoint.GetUint64() == 0)
      throw std::invalid_argument(
          "checkpoint_every must be a positive integer");
    checkpointEvery = checkpoint.GetUint64();
  }

  YAML::Node schema;
  std::string statistics;
  if (!field(input, "database_path").IsNull()) {
    const auto path = str(field(input, "database_path"));
    if (!std::filesystem::is_directory(path) ||
        !std::filesystem::exists(std::filesystem::path(path) / "schema"))
      throw std::invalid_argument(
          "database_path must name an existing NeuG database");
    neug::NeugDB db;
    neug::NeugDBConfig config(path, 1);
    if (collectionLimits) config.degree_statistics_limits = *collectionLimits;
    config.mode = neug::DBMode::READ_ONLY;
    config.enable_auto_compaction = false;
    config.compact_on_close = false;
    config.checkpoint_on_close = false;
    config.checkpoint_after_recovery = false;
    if (!db.Open(config))
      throw std::runtime_error("Cannot open read-only database");
    auto dumped = neug::Schema::DumpToYaml(db.schema());
    if (!dumped)
      throw std::runtime_error(dumped.error().ToString());
    schema = dumped.value();
    statistics = collectionLimits ? db.graph().get_statistics_json(*collectionLimits)
                                  : db.graph().get_statistics_json();
    db.Close();
  } else {
    schema = YAML::LoadFile(str(field(input, "schema")));
    statistics = read(str(field(input, "stats_path")));
  }
  // Optional explicit statistics can replace the exported counts, for example
  // an externally prepared representative snapshot. Its provenance is output.
  if (!field(input, "stats_path").IsNull())
    statistics = read(str(field(input, "stats_path")));
  rapidjson::Document stats;
  stats.Parse(statistics.data(), statistics.size());
  if (stats.HasParseError() || !stats.IsObject())
    throw std::invalid_argument("Statistics must be a JSON object");
  if (collectionLimits) {
    auto& allocator = stats.GetAllocator();
    V provenance(rapidjson::kObjectType);
    provenance.AddMember("collector", "PropertyGraph::get_statistics_json", allocator);
    provenance.AddMember("scope", "source_graph_only", allocator);
    provenance.AddMember("source_database", V(str(input["database_path"]).c_str(), allocator), allocator);
    provenance.AddMember("opens_source_database", true, allocator);
    provenance.AddMember("executes_queries", false, allocator);
    provenance.AddMember("executes_fills", false, allocator);
    provenance.AddMember("physical_builds", uint64_t{0}, allocator);
    provenance.AddMember("query_latencies_used", false, allocator);
    provenance.AddMember("measured_candidate_rows_used", false, allocator);
    provenance.AddMember("measured_candidate_space_used", false, allocator);
    provenance.AddMember("hypothetical_candidate_statistics_used", false, allocator);
    V budget;
    budget.CopyFrom(stats["degree_statistics"]["collection_budget"], allocator);
    provenance.AddMember("collection_budget", budget, allocator);
    // Binary/source hashes and before/after database snapshots belong to the
    // caller's independent collection manifest, not inferred graph metadata.
    stats.AddMember("degree_statistics_provenance", provenance, allocator);
    rapidjson::StringBuffer buffer;
    rapidjson::Writer<rapidjson::StringBuffer> writer(buffer);
    stats.Accept(writer);
    statistics = buffer.GetString();
  }

  const auto baseSchemaText = YAML::Dump(schema);
  if (!field(input, "schema_output").IsNull())
    write(str(field(input, "schema_output")), baseSchemaText + "\n");
  if (!field(input, "stats_output").IsNull())
    write(str(field(input, "stats_output")), statistics + "\n");
  addCatalogProperties(schema, input);
  neug::main::MetadataManager metadata;
  metadata.updateSchema(schema);
  metadata.updateStats(statistics);
  const auto catalogEntries = registerCatalogFills(input, metadata);
  // Hypothetical catalogs can contain more candidate tables than any one
  // selected physical database. Logical binding/costing uses catalog IDs,
  // not the storage layer's narrower label_t. Only explicit physical builder
  // diagnostics need a storage Schema, so load it lazily for those requests.
  std::optional<neug::Schema> executionSchema;
  bool physicalBuildersInitialized = !field(input, "database_path").IsNull();

  Json json;
  json.root.SetObject();
  json.put(json.root, "complete", false);
  json.put(json.root, "cost_unit", std::string("planner_cost_units"));
  json.put(json.root, "cardinality_unit", std::string("estimated_rows"));
  json.put(json.root, "executes_queries", false);
  json.put(json.root, "uses_fill_rewriter", false);
  json.put(json.root, "implicit_rewrite_disabled", true);
  json.put(json.root, "executes_fills", false);
  json.put(json.root, "catalog_definition_source", std::string("explicit_catalog_fills"));
  V entries(rapidjson::kArrayType);
  for (const auto& name : catalogEntries)
    entries.PushBack(json.text(name), json.root.GetAllocator());
  json.put(json.root, "registered_catalog_entries", std::move(entries));
  V definitions(rapidjson::kArrayType);
  {
    neug::main::ClientContext catalogContext(&metadata);
    for (const auto& name : catalogEntries)
      for (const auto* entry : catalogContext.getCatalog()->getExtendedIndexEntries(catalogContext.getTransaction())) {
        if (entry->getName() != name) continue;
        const auto& info = entry->getAuxInfo().cast<neug::catalog::FillIndexAuxInfo>();
        V definition(rapidjson::kObjectType), columns(rapidjson::kArrayType);
        json.put(definition, "index_name", name);
        json.put(definition, "target_table", info.getTableName());
        for (const auto& column : info.getTargetColumns())
          columns.PushBack(json.text(column), json.root.GetAllocator());
        json.put(definition, "target_columns", std::move(columns));
        json.put(definition, "source_query", info.getSourceQuery());
        json.put(definition, "source_query_sha256", sha256(info.getSourceQuery()));
        definitions.PushBack(definition, json.root.GetAllocator());
      }
  }
  json.put(json.root, "registered_catalog_definitions", std::move(definitions));
  json.put(json.root, "explicit_set_recipe_supported", true);
  json.put(json.root, "checkpoint_every", checkpointEvery);
  json.put(json.root, "schema_yaml", baseSchemaText);
  const auto& includeStatistics = field(input, "include_statistics_output");
  if (!includeStatistics.IsNull() && !includeStatistics.IsBool())
    throw std::invalid_argument("include_statistics_output must be a boolean");
  const bool statisticsIncluded = includeStatistics.IsNull() || includeStatistics.GetBool();
  json.put(json.root, "statistics_included", statisticsIncluded);
  if (statisticsIncluded) json.put(json.root, "statistics", json.copy(stats));
  if (collectionLimits) {
    json.put(json.root, "source_statistics_only", true);
    json.put(json.root, "statistics_collection_limits",
             json.copy(stats["degree_statistics"]["collection_budget"]));
  }
  if (!field(input, "database_path").IsNull())
    json.put(json.root, "database_path", str(field(input, "database_path")));
  if (!field(input, "stats_path").IsNull())
    json.put(json.root, "stats_path", str(field(input, "stats_path")));
  if (!field(input, "catalog_properties").IsNull())
    json.put(json.root, "catalog_properties",
             json.copy(field(input, "catalog_properties")));
  if (!field(input, "catalog_fills").IsNull())
    json.put(json.root, "catalog_fills", json.copy(field(input, "catalog_fills")));
  json.put(json.root, "queries", V(rapidjson::kArrayType));
  json.save(outputPath);
  std::set<std::string> seen;
  uint64_t completedQueries = 0;
  for (const auto& query : queries.GetArray()) {
    V result(rapidjson::kObjectType);
    try {
      const auto id = str(field(query, "id"));
      json.put(result, "id", id);
      if (id.empty() || !seen.insert(id).second)
        throw std::invalid_argument("Query IDs must be nonempty and unique");
      const auto cypher = str(field(query, "cypher"));
      const auto& updateOption = field(query, "allow_property_updates");
      if (!updateOption.IsNull() && !updateOption.IsBool())
        throw std::invalid_argument("allow_property_updates must be a boolean");
      const bool allowPropertyUpdates = updateOption.IsBool() && updateOption.GetBool();
      const auto& discoverOption = field(query, "discover_index_rewrite_recipes");
      const auto& recipeOption = field(query, "index_rewrite_recipe");
      if (!discoverOption.IsNull() && !discoverOption.IsBool())
        throw std::invalid_argument("discover_index_rewrite_recipes must be a boolean");
      const bool discoverRecipes = discoverOption.IsBool() && discoverOption.GetBool();
      const bool explicitRecipe = !recipeOption.IsNull();
      if (explicitRecipe && (!recipeOption.IsArray() || recipeOption.Size() > 1))
        throw std::invalid_argument("index_rewrite_recipe must contain zero or one complete SET choice");
      if ((discoverRecipes || explicitRecipe) && (!allowPropertyUpdates ||
          (discoverRecipes && explicitRecipe)))
        throw std::invalid_argument("Recipe discovery/replay requires scalar updates and separate jobs");
      neug::main::ClientContext context(&metadata);
      auto parsed = neug::parser::Parser::parseQuery(cypher);
      if (parsed.size() != 1)
        throw std::invalid_argument("Expected exactly one read query");
      neug::binder::Binder binder(&context);
      bindParameters(binder, context, query);
      auto bound = binder.bindForIndexEnumeration(*parsed[0]);
      requireEstimableQuery(*bound, allowPropertyUpdates);
      bool noDependentMaintenance = false;
      if (allowPropertyUpdates) {
        auto dependencies = propertyMaintenanceDependencies(json, *bound, context);
        noDependentMaintenance = dependencies.Empty();
        json.put(result, "property_update_maintenance_dependencies", std::move(dependencies));
        json.put(result, "no_dependent_fill_maintenance", noDependentMaintenance);
        if (!noDependentMaintenance)
          throw std::invalid_argument("Property update work is unknown with dependent or unproved FILL maintenance");
        json.put(result, "property_update_cost_contract",
            std::string("scalar_updates_without_dependent_fill_maintenance"));
      }
      std::string updateProof;
      if (discoverRecipes || explicitRecipe) {
        json.root["uses_fill_rewriter"].SetBool(true);
        // Bind the original immutable text through ordinary semantic
        // normalization while global implicit rewriting remains disabled.
        // The dedicated pass alone discovers/replays the explicit choice.
        neug::binder::Binder recipeBinder(&context);
        auto original = recipeBinder.bind(*parsed[0]);
        if (!neug::binder::isIndependentTerminalPropertySet(*original, context))
          throw std::invalid_argument("Recipe requires one independent terminal scalar SET");
        std::vector<std::string> recipe;
        if (explicitRecipe)
          for (const auto& choice : recipeOption.GetArray()) {
            recipe.push_back(str(choice));
            if (!recipe.back().starts_with("terminal-set/"))
              throw std::invalid_argument("Only complete terminal-SET recipes are supported");
          }
        recipeBinder.setIndexRewriteReplay(recipe);
        neug::binder::rewriteComputationPrefixes(*original, context, &recipeBinder);
        if (!recipeBinder.indexRewriteReplayComplete() ||
            (!recipe.empty() && recipeBinder.getPropertyUpdateReadPrefixProof().empty()))
          throw std::invalid_argument("Explicit SET recipe could not replay its proof");
        V choices(rapidjson::kArrayType);
        for (const auto& choice : recipeBinder.getIndexRewriteNextChoices())
          choices.PushBack(json.text(choice), json.root.GetAllocator());
        json.put(result, "index_rewrite_recipe_choices", std::move(choices));
        json.put(result, "index_rewrite_recipe_discovery", discoverRecipes);
        if (explicitRecipe) json.put(result, "index_rewrite_recipe", json.copy(recipeOption));
        updateProof = recipeBinder.getPropertyUpdateReadPrefixProof();
        bound.reset(static_cast<neug::binder::BoundRegularQuery*>(original.release()));
        json.put(result, "original_command_sha256", sha256(cypher));
      }
      std::unique_ptr<neug::planner::LogicalPlan> plan;
      const auto& executionPlan = field(query, "execution_plan");
      if (!executionPlan.IsNull() && !executionPlan.IsBool())
        throw std::invalid_argument("execution_plan must be a boolean");
      const auto& physicalTrace = field(query, "physical_features");
      if (!physicalTrace.IsNull() && !physicalTrace.IsBool())
        throw std::invalid_argument("physical_features must be a boolean");
      const bool exportPhysical = physicalTrace.IsBool() && physicalTrace.GetBool();
      const bool useExecutionPlan = discoverRecipes || explicitRecipe || exportPhysical ||
          (executionPlan.IsBool() && executionPlan.GetBool());
      // Preserve the unoptimized enumeration probe by default. Costing a
      // frozen request can instead use exactly the normal preparation path,
      // including optimizer passes and variadic-anchor alternatives. Values
      // must already be bound: typed NULL placeholders are not observations
      // of the parameter distribution and must not be constant-folded here.
      std::unique_ptr<neug::main::PreparedStatement> prepared;
      if (discoverRecipes || explicitRecipe) {
        if (!binder.getParameterMap().empty())
          throw std::invalid_argument("SET recipe estimation requires concrete original command text");
        neug::planner::Planner planner(&context);
        plan = planner.getBestPlan(*bound);
        neug::optimizer::Optimizer::optimize(plan.get(), &context, planner.getCardinalityEstimator());
      } else if (useExecutionPlan) {
        if (!binder.getParameterMap().empty())
          throw std::invalid_argument(
              "execution_plan requires explicitly bound parameter values");
        prepared = context.prepare(cypher);
        if (!prepared->isSuccess())
          throw std::runtime_error(prepared->getErrorMessage());
        if (!prepared->isReadOnly() && !allowPropertyUpdates)
          throw std::invalid_argument("Expected a read-only prepared query");
        if (prepared->indexRewriteCostCompared || prepared->indexRewriteAlternatives ||
            prepared->indexRewriteSearchFailures)
          throw std::logic_error("Explicit estimation must not search implicit rewrites");
        plan = std::move(prepared->logicalPlan);
      } else {
        // The execution-preparation branch above plans the complete query
        // itself. Only the enumeration probe needs this unoptimized plan.
        neug::planner::Planner planner(&context);
        plan = planner.getBestPlan(*bound);
      }
      if (!plan || plan->isEmpty())
        throw std::runtime_error("Planner did not produce a logical plan");
      if (plan->hasUpdate() && !allowPropertyUpdates)
        throw std::invalid_argument("Expected a read-only logical plan");
      json.put(result, "has_property_updates", plan->hasUpdate());
      json.put(result, "allow_property_updates", allowPropertyUpdates);
      json.put(result, "cost", uint64_t(plan->getCost()));
      json.put(result, "cardinality", uint64_t(plan->getCardinality()));
      json.put(result, "operators",
               operatorTree(json, *plan->getLastOperator()));
      json.put(result, "logical_plan_stage", std::string(
          useExecutionPlan ? "execution_preparation" : "before_optimizer"));
      if (useExecutionPlan) {
        rapidjson::Document score;
        score.Parse(neug::planner::executionCostJson(
            neug::planner::estimateExecutionCost(*plan, &context,
                {allowPropertyUpdates, noDependentMaintenance})).c_str());
        json.put(result, "execution_cost", json.copy(score));
        if (!updateProof.empty()) {
          rapidjson::Document proof;
          proof.Parse(updateProof.c_str());
          if (proof.HasParseError() || !proof.IsObject())
            throw std::logic_error("Malformed engine SET proof");
          auto value = json.copy(proof);
          json.put(value, "original_command_sha256", sha256(cypher));
          uint64_t count = 0, work = 0;
          for (const auto& operation : score["operators"].GetArray())
            if (str(operation["type"]) == "SET_PROPERTY") {
              ++count;
              work += operation["local_work"].GetUint64();
            }
          if (!plan->hasUpdate() || count != 1)
            throw std::logic_error("Certified SET recipe lost its actual update operator");
          json.put(value, "set_operator_count", count);
          json.put(value, "set_local_work", work);
          json.put(result, "property_update_read_prefix_proof", std::move(value));
        }
        V search(rapidjson::kObjectType);
        json.put(search, "scope", std::string(discoverRecipes || explicitRecipe
            ? "explicit_complete_set_recipe_no_cost_search" : "v4_match_prefixes_and_legacy_route"));
        json.put(search, "compared", prepared ? prepared->indexRewriteCostCompared : false);
        json.put(search, "complete", prepared ? prepared->indexRewriteSearchComplete : true);
        json.put(search, "alternatives", prepared ? prepared->indexRewriteAlternatives : uint64_t{0});
        json.put(search, "failures", prepared ? prepared->indexRewriteSearchFailures : uint64_t{0});
        json.put(search, "selected_work", prepared ? prepared->indexRewriteSelectedWork : uint64_t{0});
        json.put(search, "original_work", prepared ? prepared->indexRewriteOriginalWork : uint64_t{0});
        json.put(result, "index_rewrite_search", std::move(search));
      }
      if (exportPhysical) {
        if (!executionSchema) {
          for (const auto* kind : {"vertex_types", "edge_types"}) {
            const auto definitions = schema["schema"][kind];
            for (const auto& definition : definitions) {
              if (definition["type_id"] &&
                  // IdIndexer reserves the maximum label_t as its sentinel.
                  definition["type_id"].as<uint64_t>() >=
                      std::numeric_limits<neug::label_t>::max())
                throw std::invalid_argument(
                    std::string("physical_features requires storage-representable ") +
                    kind + "; type_id exceeds label_t capacity");
            }
          }
          auto loaded = neug::Schema::LoadFromYamlNode(schema);
          if (!loaded)
            throw std::runtime_error(loaded.error().ToString());
          executionSchema.emplace(std::move(loaded.value()));
        }
        // Opening a database already initializes the builders. Otherwise the
        // first physical trace initializes them exactly once for this process.
        if (!physicalBuildersInitialized) {
          neug::execution::PlanParser::get().init();
          physicalBuildersInitialized = true;
        }
        json.put(result, "physical_features",
                 physicalFeatures(json, *plan, metadata, *executionSchema));
      }
      V columns(rapidjson::kArrayType);
      const auto* statementResult = prepared ? prepared->getStatementResult() : bound->getStatementResult();
      for (const auto& expression : statementResult->getColumns()) {
        V column(rapidjson::kObjectType);
        json.put(column, "name", expression->toString());
        json.put(column, "type", expression->getDataType().toString());
        columns.PushBack(column, json.root.GetAllocator());
      }
      json.put(result, "columns", std::move(columns));
      const auto& wireColumns = field(query, "wire_columns");
      if (!wireColumns.IsNull() && !wireColumns.IsBool())
        throw std::invalid_argument("wire_columns must be a boolean");
      if (wireColumns.IsBool() && wireColumns.GetBool()) {
        // Use the same alias registry and frozen public names as
        // GResultSchema::infer. Logical expression text is not the wire name
        // of an unaliased property or computed expression.
        // Derive the wire contract through normal binding independently of
        // the enumeration/cost plan. Parameter placeholders identify types;
        // they are never observations used to price an execution here.
        std::unique_ptr<neug::binder::BoundStatement> wireBound;
        std::unique_ptr<neug::planner::LogicalPlan> wirePlan;
        const auto* wireStatementResult = statementResult;
        const auto* aliasPlan = plan.get();
        if (!useExecutionPlan) {
          neug::binder::Binder wireBinder(&context);
          // Connection::Query prepares the parameterized text before reading
          // runtime values. Let normal binding infer parameter types too;
          // injecting pretyped placeholders can remove implicit casts and
          // change the unique names of later unaliased expressions.
          wireBound = wireBinder.bind(*parsed[0]);
          neug::planner::Planner wirePlanner(&context);
          wirePlan = wirePlanner.getBestPlan(*wireBound);
          aliasPlan = wirePlan.get();
          wireStatementResult = wireBound->getStatementResult();
        }
        auto aliases = std::make_shared<neug::gopt::GAliasManager>(*aliasPlan);
        // Update-only statements have no public result columns. Their child
        // scope still contains internal identities, which GResultSchema
        // intentionally excludes from the wire response.
        const auto expressions = neug::gopt::GResultSchema::inferFromExpr(*aliasPlan)
            ? aliasPlan->getOutputExpressions()
            : neug::binder::expression_vector{};
        const auto names = wireStatementResult->getColumnNames();
        V wire(rapidjson::kArrayType);
        for (size_t i = 0; i < expressions.size(); ++i) {
          const auto& expression = expressions[i];
          const auto alias = aliases->getGAliasName(
              aliases->getAliasId(expression->getUniqueName()));
          const auto name = alias.queryName.has_value()
              ? (names.size() == expressions.size() ? names[i] : alias.queryName.value())
              : alias.uniqueName;
          V column(rapidjson::kObjectType);
          json.put(column, "name", name);
          json.put(column, "type", expression->getDataType().toString());
          wire.PushBack(column, json.root.GetAllocator());
        }
        json.put(result, "wire_columns", std::move(wire));
        json.put(result, "wire_binding_scope", std::string("normal_query_text_without_parameter_literal_substitution"));
        json.put(result, "wire_column_source", std::string("GResultSchema_alias_contract"));
      }
      json.put(result, "ok", true);
    } catch (const std::exception& error) {
      json.put(result, "ok", false);
      json.put(result, "error", std::string(error.what()));
    }
    json.root["queries"].PushBack(result, json.root.GetAllocator());
    // An interrupted batch loses at most checkpointEvery-1 completed results;
    // the prior atomic checkpoint remains valid. The default saves each query.
    if (++completedQueries % checkpointEvery == 0)
      json.save(outputPath);
  }
  json.root["complete"].SetBool(true);
  json.save(outputPath);
  return 0;
}
}  // namespace

int main(int argc, char** argv) {
  if (argc != 3) {
    std::cerr << "Usage: estimate_index_queries INPUT.json OUTPUT.json\n";
    return 2;
  }
  try {
    // This standalone tool has always promised uses_fill_rewriter=false. Make
    // the promise independent of the caller's environment, including when
    // definitions are supplied solely for their statistical contracts.
    if (setenv("NEUG_DISABLE_INDEX_REWRITE", "1", 1) != 0)
      throw std::runtime_error("Cannot disable implicit index rewriting");
    return estimate(argv[1], argv[2]);
  } catch (const std::exception& error) {
    std::cerr << "estimate_index_queries: " << error.what() << '\n';
    return 1;
  }
}
