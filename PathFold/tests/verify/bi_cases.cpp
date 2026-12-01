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
#include "bi_cases.h"

#include <algorithm>
#include <cctype>
#include <filesystem>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <utility>

namespace bi_verify {
namespace {

std::string trim(std::string value) {
  const auto first = value.find_first_not_of(" \t\r\n");
  if (first == std::string::npos)
    return {};
  return value.substr(first, value.find_last_not_of(" \t\r\n") - first + 1);
}

std::string upper(std::string value) {
  std::transform(value.begin(), value.end(), value.begin(),
                 [](unsigned char c) { return std::toupper(c); });
  return value;
}

std::vector<std::string> originalStatements(const std::string& name) {
  const auto path =
      std::filesystem::path(__FILE__).parent_path().parent_path() / "index" /
      name / "index.cypher";
  std::ifstream input(path);
  if (!input)
    throw std::runtime_error("Cannot read original BI index: " + path.string());
  std::ostringstream contents;
  contents << input.rdbuf();
  std::vector<std::string> statements;
  std::string current;
  char quote = 0;
  for (const char c : contents.str()) {
    if ((c == '\'' || c == '"') && (quote == 0 || quote == c))
      quote = quote == 0 ? c : 0;
    if (c == ';' && quote == 0) {
      if (!trim(current).empty())
        statements.push_back(trim(current));
      current.clear();
    } else {
      current += c;
    }
  }
  if (!trim(current).empty())
    statements.push_back(trim(current));
  return statements;
}

std::string representativeOriginalQuery(const std::string& name) {
  const auto root =
      std::filesystem::path(__FILE__).parent_path().parent_path().parent_path();
  const auto path = root / "examples" / "cpp" / "query_templates" /
                    "ldbc-bi" / name / "baseline.cypher";
  std::ifstream input(path);
  if (!input)
    throw std::runtime_error("Cannot read original BI query: " + path.string());
  std::ostringstream contents;
  contents << input.rdbuf();
  auto query = contents.str();
  // This tag is present in the supplied SF1 snapshot and has both POST and
  // COMMENT HASTAG witnesses. Keep the original OPTIONAL/aggregation stages;
  // this is a real workload fallback probe, not a source-definition proxy.
  const std::string tag = "Mohammed_Zahir_Shah";
  const auto position = query.find("{}");
  if (position == std::string::npos)
    throw std::runtime_error("Missing original BI tag parameter");
  query.replace(position, 2, tag);
  if (query.find("{}") != std::string::npos)
    throw std::runtime_error("Unbound original BI query parameter");
  return query;
}

// These oracle cases intentionally retain the original BI definitions under
// tests/index. Keep their mutation fixtures independent of the Exp1 catalog,
// whose query set and materialization targets can change.
const std::vector<inc_test::EdgeGroup>& verificationGroups() {
  static const std::vector<inc_test::EdgeGroup> groups = {
      {"ISLOCATEDIN", {{"PERSON", "ISLOCATEDIN", "PLACE", {"creationDate"}, {}}}, {}},
      {"ISPARTOF", {{"PLACE", "ISPARTOF", "PLACE", {}, {}}}, {}},
      {"REPLYOF", {{"COMMENT", "REPLYOF", "COMMENT", {"creationDate"}, {}},
                    {"COMMENT", "REPLYOF", "POST", {"creationDate"}, {}}}, {}},
      {"LIKES", {{"PERSON", "LIKES", "COMMENT", {"creationDate"}, {}},
                  {"PERSON", "LIKES", "POST", {"creationDate"}, {}}}, {}},
      {"HASCREATOR", {{"COMMENT", "HASCREATOR", "PERSON", {"creationDate"}, {}},
                       {"POST", "HASCREATOR", "PERSON", {"creationDate"}, {}}}, {}},
      {"CONTAINEROF", {{"FORUM", "CONTAINEROF", "POST", {"creationDate"}, {}}}, {}},
      {"STUDYAT", {{"PERSON", "STUDYAT", "ORGANISATION", {"classYear", "creationDate"}, {}}}, {}},
  };
  return groups;
}

std::vector<inc_test::EdgeGroup> groupsFor(
    const std::string& base, const std::vector<std::string>& group_names,
    const std::string& target = {}) {
  std::vector<inc_test::EdgeGroup> result;
  for (const auto& name : group_names) {
    const auto& groups = verificationGroups();
    const auto found = std::find_if(groups.begin(), groups.end(),
        [&](const auto& group) { return group.name == name; });
    if (found == groups.end())
      throw std::runtime_error("Unknown mutation group for " + base + ": " + name);
    result.push_back(*found);
    if (!target.empty()) result.back().fill_targets = {target};
  }
  return result;
}

struct SampleEdge {
  std::string group;
  std::string source;
  std::string edge;
  std::string destination;
  // Empty means that this endpoint may have several source-pattern labels.
  std::string source_label;
  std::string destination_label;
};

bool narrowSampleEndpoint(std::string& pattern, const std::string& variable,
                          const std::string& label) {
  // These patterns are generated below with explicit, property-free node
  // declarations. Narrow that original declaration: a second MATCH(var:TYPE)
  // unions binder labels, and label(var) string predicates are not reliable
  // on the current execution path. Neither would select the physical variant.
  const auto declaration = pattern.find("(" + variable + ":");
  if (declaration == std::string::npos)
    throw std::runtime_error("Sampler endpoint has no declared labels: " +
                             variable);
  const auto begin = declaration + variable.size() + 2;
  const auto end = pattern.find_first_of(" )\t\r\n{", begin);
  if (end == std::string::npos)
    throw std::runtime_error("Malformed sampler endpoint: " + variable);
  const auto declared = pattern.substr(begin, end - begin);
  std::istringstream labels(declared);
  std::string candidate;
  bool present = false;
  while (std::getline(labels, candidate, ':'))
    present |= upper(candidate) == upper(label);
  if (present)
    pattern.replace(begin, end - begin, label);
  return present;
}

void selectWitnessSamples(BiCase& spec, const std::string& source_pattern,
                          const std::vector<SampleEdge>& candidates,
                          const std::string& selected_group = {}) {
  for (const auto& group : spec.edge_groups) {
    if (!selected_group.empty() && group.name != selected_group)
      continue;
    auto& queries = spec.sample_queries[group.name];
    for (const auto& variant : group.variants) {
      const SampleEdge* selected = nullptr;
      for (const auto& edge : candidates) {
        if (edge.group != group.name)
          continue;
        if (!selected)
          selected = &edge;
        if ((edge.source_label.empty() ||
             edge.source_label == variant.source_label) &&
            (edge.destination_label.empty() ||
             edge.destination_label == variant.destination_label)) {
          selected = &edge;
          break;
        }
      }
      if (!selected)
        throw std::runtime_error("Missing witness sampler for " + spec.name +
                                 "/" + group.name);
      // When a physical variant cannot occur in this source pattern, the
      // constant-false restriction produces an empty sample. Never
      // substitute unrelated raw edges and call a no-op update successful.
      auto pattern = source_pattern;
      const bool source_matches =
          narrowSampleEndpoint(pattern, selected->source, variant.source_label);
      const bool destination_matches = narrowSampleEndpoint(
          pattern, selected->destination, variant.destination_label);
      if (!source_matches || !destination_matches) {
        pattern += upper(pattern).find(" WHERE ") == std::string::npos
                       ? " WHERE false"
                       : " AND false";
      }
      std::string query = pattern + " RETURN DISTINCT " + selected->source +
                          ".id, " + selected->destination + ".id";
      // Keep witness selection independent of edge-alias retention in complex
      // intersect plans. The driver fetches original properties by the chosen
      // physical label and directed endpoint pair before any mutation.
      query += " ORDER BY " + selected->source + ".id, " +
               selected->destination + ".id";
      queries.push_back(std::move(query));
    }
  }
}

std::string fillSource(const std::string& statement) {
  const auto from = upper(statement).find(" FROM ");
  const auto open = statement.find('(', from);
  const auto close = statement.find_last_of(')');
  if (from == std::string::npos || open == std::string::npos || close <= open)
    throw std::runtime_error("Malformed original FILL statement");
  return trim(statement.substr(open + 1, close - open - 1));
}

std::pair<std::string, std::string> fillTarget(const std::string& statement) {
  const auto open = statement.find('(');
  const auto close = statement.find(')', open);
  return {upper(trim(statement.substr(5, open - 5))),
          trim(statement.substr(open + 1, close - open - 1))};
}

std::vector<std::string> directTargetReads(const std::string& table,
                                           const std::string& property) {
  return {"MATCH (n:" + table + ") RETURN n.id, n." + property};
}

std::string addDistinctToCount(std::string query) {
  const auto pos = upper(query).rfind("COUNT(");
  if (pos == std::string::npos)
    throw std::runtime_error("COUNT probe has no aggregate");
  query.insert(pos + 6, "DISTINCT ");
  return query;
}

BiCase originalCase(const inc_test::IndexSpec& spec) {
  BiCase result;
  result.name = result.base_name = spec.name;
  result.notes =
      "Original supported index.cypher; full carrier values including zero "
      "groups are checked against an independent source-only oracle.";
  size_t index = 0;
  for (const auto& statement : originalStatements(spec.name)) {
    SetupStep step{"original_" + std::to_string(++index), statement};
    if (upper(statement).starts_with("FILL ")) {
      const auto [table, property] = fillTarget(statement);
      step.label = table + "(" + property + ")";
      const auto source = fillSource(statement);
      // Enumerate the carrier universe independently and pad absent COUNT
      // groups with zero in the driver. An OPTIONAL expansion of a cyclic
      // source is unnecessarily expensive on SF1.
      result.checks.push_back({step.label,
                               directTargetReads(table, property).front(),
                               source, "MATCH (n:" + table + ") RETURN n.id"});
      const auto marker = "fill_" + table + "_" + property + "_";
      result.rewrites.push_back(
          {step.label + "_exact", source, true, {marker}});
      result.rewrites.push_back({step.label + "_distinct_fallback",
                                 addDistinctToCount(source),
                                 false,
                                 {marker}});
    }
    result.setup.push_back(std::move(step));
  }
  result.edge_groups = spec.edge_groups;
  if (spec.name == "bi5") {
    selectWitnessSamples(
        result, "MATCH (liker:PERSON)-[like:LIKES]->(message:COMMENT:POST)",
        {{"LIKES", "liker", "like", "message", "PERSON", ""}}, "LIKES");
    selectWitnessSamples(
        result,
        "MATCH (reply:COMMENT)-[replyEdge:REPLYOF]->(message:COMMENT:POST)",
        {{"REPLYOF", "reply", "replyEdge", "message", "COMMENT", ""}},
        "REPLYOF");
  } else if (spec.name == "bi6") {
    selectWitnessSamples(
        result,
        "MATCH (creator:PERSON)<-[creatorEdge:HASCREATOR]-"
        "(message:COMMENT:POST)<-[like:LIKES]-(liker:PERSON)",
        {{"LIKES", "liker", "like", "message", "PERSON", ""},
         {"HASCREATOR", "message", "creatorEdge", "creator", "", "PERSON"}});
  }
  if (spec.name == "bi5" || spec.name == "bi6") {
    result.rewrites.push_back(
        {"original_bi_optional_query_fallback",
         representativeOriginalQuery(spec.name), false,
         spec.name == "bi5"
             ? std::vector<std::string>{"fill_COMMENT_likeCount_",
                                        "fill_POST_likeCount_",
                                        "fill_COMMENT_replyCount_",
                                        "fill_POST_replyCount_"}
             : std::vector<std::string>{"fill_PERSON_likeCount_"}});
  }
  return result;
}

BiCase derivedCountCase(std::string name, std::string base, std::string table,
                        std::string source_label, std::string destination_label,
                        std::string source_pattern, std::string source_variable,
                        std::string destination_variable,
                        std::vector<std::string> group_names, std::string notes,
                        std::vector<SampleEdge> sample_edges) {
  BiCase result;
  result.name = std::move(name);
  result.base_name = std::move(base);
  result.notes = std::move(notes);
  const std::string keys =
      source_variable + ".id, " + destination_variable + ".id, ";
  const auto source = source_pattern + " RETURN " + keys + "COUNT(*)";
  result.setup = {
      {"create_count_carrier", "CREATE REL TABLE " + table + "(FROM " +
                                   source_label + " TO " + destination_label +
                                   ", witnessCount INT64)"},
      {"fill_count_carrier", "FILL " + table + "() FROM (" + source + ")"}};
  result.checks.push_back({"all_materialized_groups",
                           "MATCH (a:" + source_label + ")-[e:" + table +
                               "]->(b:" + destination_label +
                               ") RETURN a.id, b.id, e.witnessCount",
                           source});
  const auto marker = "fill_" + table + "_";
  result.rewrites.push_back({"exact_count", source, true, {marker}});
  result.rewrites.push_back({"distinct_fallback",
                             source_pattern + " RETURN " + keys +
                                 "COUNT(DISTINCT " + source_variable + ")",
                             false,
                             {marker}});
  result.edge_groups = groupsFor(result.base_name, group_names, table + "()");
  selectWitnessSamples(result, source_pattern, sample_edges);
  return result;
}

BiCase likeIdSumCase() {
  BiCase result;
  result.name = "bi6_like_id_sum";
  result.base_name = "bi6";
  result.notes =
      "POST-only creator/liker endpoint state with public SUM(message.id) "
      "and COUNT(message.id). Exercises signed integer state, affine SUM "
      "finalization and aggregate aliases across WITH on real SF1 values.";
  const std::string table = "VERIFY_BI6_LIKE_SUM";
  const auto marker = "fill_" + table + "_";
  const std::string pattern =
      "MATCH (creator:PERSON)<-[creatorEdge:HASCREATOR]-(message:POST)"
      "<-[like:LIKES]-(liker:PERSON)";
  const std::string source =
      pattern +
      " RETURN creator.id, liker.id, SUM(message.id), COUNT(message.id)";
  result.setup = {
      {"create_sum_count_carrier",
       "CREATE REL TABLE " + table +
           "(FROM PERSON TO PERSON, idSum INT64, nonnullCount INT64)"},
      {"fill_sum_count_carrier", "FILL " + table + "() FROM (" + source + ")"}};
  result.checks = {{"all_sum_and_count_groups",
                    "MATCH (a:PERSON)-[e:" + table +
                        "]->(b:PERSON) "
                        "RETURN a.id, b.id, e.idSum, e.nonnullCount",
                    source}};
  result.rewrites = {
      {"exact_sum",
       pattern + " RETURN creator.id, liker.id, SUM(message.id)",
       true,
       {marker}},
      {"affine_sum",
       pattern + " RETURN creator.id, liker.id, SUM(2*message.id+1)",
       true,
       {marker}},
      {"affine_sum_with_alias",
       pattern + " WITH creator.id AS cid, liker.id AS lid, "
                 "SUM(2*message.id+1) AS total RETURN cid, lid, total",
       true,
       {marker}},
      {"distinct_sum_fallback",
       pattern + " RETURN creator.id, liker.id, SUM(DISTINCT message.id)",
       false,
       {marker}}};
  result.edge_groups = groupsFor("bi6", {"LIKES", "HASCREATOR"}, table + "()");
  selectWitnessSamples(
      result, pattern,
      {{"HASCREATOR", "message", "creatorEdge", "creator", "POST", "PERSON"},
       {"LIKES", "liker", "like", "message", "PERSON", "POST"}});
  return result;
}

std::vector<BiCase> makeCases() {
  std::vector<BiCase> result;
  for (const std::string name : {"bi5", "bi6"}) {
    auto groups = groupsFor(name, name == "bi5"
        ? std::vector<std::string>{"LIKES", "REPLYOF"}
        : std::vector<std::string>{"LIKES", "HASCREATOR"});
    for (auto& group : groups) {
      group.fill_targets = name == "bi6" ? std::vector<std::string>{"PERSON(likeCount)"}
          : group.name == "LIKES" ? std::vector<std::string>{"COMMENT(likeCount)", "POST(likeCount)"}
                                 : std::vector<std::string>{"COMMENT(replyCount)", "POST(replyCount)"};
    }
    result.push_back(originalCase({name, {}, std::move(groups)}));
  }

  // Country-name projection itself is unsupported. These cases store path
  // witness counts keyed by (person ID, country ID), not the scalar name.
  for (const std::string base : {"bi3", "bi10", "bi11", "bi13"}) {
    result.push_back(derivedCountCase(
        base + "_country_count", base, "VERIFY_" + upper(base) + "_COUNTRY",
        "PERSON", "PLACE",
        "MATCH (person:PERSON)-[location:ISLOCATEDIN]->(city:PLACE)"
        "-[part:ISPARTOF]->(country:PLACE)",
        "person", "country", {"ISLOCATEDIN", "ISPARTOF"},
        "Canonical two-hop country path count; a related positive case, "
        "not an implementation of scalar countryName projection.",
        {{"ISLOCATEDIN", "person", "location", "city", "PERSON", "PLACE"},
         {"ISPARTOF", "city", "part", "country", "PLACE", "PLACE"}}));
  }
  result.push_back(derivedCountCase(
      "bi3_direct_reply_count", "bi3", "VERIFY_BI3_REPLY", "COMMENT", "POST",
      "MATCH (message:COMMENT)-[reply:REPLYOF]->(post:POST)", "message", "post",
      {"REPLYOF"},
      "Direct reply count only; does not claim recursive ROOT_POST "
      "or DISTINCT message semantics.",
      {{"REPLYOF", "message", "reply", "post", "COMMENT", "POST"}}));
  result.push_back(derivedCountCase(
      "bi4_fixed_reply_count", "bi4", "VERIFY_BI4_REPLY_AUTHOR", "FORUM",
      "PERSON",
      "MATCH "
      "(forum:FORUM)-[container:CONTAINEROF]->(post:POST)<-[reply:REPLYOF]-"
      "(message:COMMENT)-[creator:HASCREATOR]->(person:PERSON)",
      "forum", "person", {"CONTAINEROF", "REPLYOF", "HASCREATOR"},
      "One fixed reply hop and non-DISTINCT witness COUNT, without claiming "
      "the original recursive COUNT(DISTINCT message) semantics.",
      {{"CONTAINEROF", "forum", "container", "post", "FORUM", "POST"},
       {"REPLYOF", "message", "reply", "post", "COMMENT", "POST"},
       {"HASCREATOR", "message", "creator", "person", "COMMENT", "PERSON"}}));
  result.push_back(derivedCountCase(
      "bi9_direct_reply_count", "bi9", "VERIFY_BI9_REPLY", "COMMENT", "POST",
      "MATCH (message:COMMENT)-[reply:REPLYOF]->(post:POST)", "message", "post",
      {"REPLYOF"},
      "Direct reply count; recursive transitive ROOT_POST is not "
      "advertised as implemented.",
      {{"REPLYOF", "message", "reply", "post", "COMMENT", "POST"}}));
  result.push_back(derivedCountCase(
      "bi14a_reply_count", "bi14a", "VERIFY_BI14_REPLY", "PERSON", "PERSON",
      "MATCH (a:PERSON)<-[replyCreator:HASCREATOR]-(reply:COMMENT)"
      "-[replyEdge:REPLYOF]->(message:COMMENT:POST)"
      "-[messageCreator:HASCREATOR]->(b:PERSON)",
      "a", "b", {"HASCREATOR", "REPLYOF"},
      "Directed reply contribution on a derived endpoint carrier; does not "
      "overwrite MANY_MANY KNOWS edges or compute the full BI14 score.",
      {{"HASCREATOR", "reply", "replyCreator", "a", "COMMENT", "PERSON"},
       {"HASCREATOR", "message", "messageCreator", "b", "", "PERSON"},
       {"REPLYOF", "reply", "replyEdge", "message", "COMMENT", ""}}));
  result.push_back(derivedCountCase(
      "bi14a_like_count", "bi14a", "VERIFY_BI14_LIKE", "PERSON", "PERSON",
      "MATCH (a:PERSON)-[like:LIKES]->(message:COMMENT:POST)"
      "-[creator:HASCREATOR]->(b:PERSON)",
      "a", "b", {"HASCREATOR", "LIKES"},
      "Directed like contribution on a derived endpoint carrier; distinct "
      "from the unsupported existing KNOWS carrier definition.",
      {{"LIKES", "a", "like", "message", "PERSON", ""},
       {"HASCREATOR", "message", "creator", "b", "", "PERSON"}}));
  result.push_back(derivedCountCase(
      "bi15a_fixed_reply_count", "bi15a", "VERIFY_BI15_REPLY", "PERSON",
      "PERSON",
      "MATCH (a:PERSON)<-[replyCreator:HASCREATOR]-(reply:COMMENT)"
      "-[replyEdge:REPLYOF]->(post:POST)-[postCreator:HASCREATOR]->(b:PERSON), "
      "(forum:FORUM)-[container:CONTAINEROF]->(post)",
      "a", "b", {"HASCREATOR", "REPLYOF", "CONTAINEROF"},
      "Integer reply witness count with a direct forum/post join. It does "
      "not approximate the floating half-weight or recursive BI15 score.",
      {{"HASCREATOR", "reply", "replyCreator", "a", "COMMENT", "PERSON"},
       {"HASCREATOR", "post", "postCreator", "b", "POST", "PERSON"},
       {"REPLYOF", "reply", "replyEdge", "post", "COMMENT", "POST"},
       {"CONTAINEROF", "forum", "container", "post", "FORUM", "POST"}}));
  result.push_back(derivedCountCase(
      "bi17_direct_forum_count", "bi17", "VERIFY_BI17_FORUM", "COMMENT",
      "FORUM",
      "MATCH (message:COMMENT)-[reply:REPLYOF]->(post:POST)"
      "<-[container:CONTAINEROF]-(forum:FORUM)",
      "message", "forum", {"REPLYOF", "CONTAINEROF"},
      "Direct reply/forum path count without recursive ROOT_POST or "
      "dependencies on another FILL's materialized data.",
      {{"REPLYOF", "message", "reply", "post", "COMMENT", "POST"},
       {"CONTAINEROF", "forum", "container", "post", "FORUM", "POST"}}));
  result.push_back(derivedCountCase(
      "bi19a_reply_count", "bi19a", "VERIFY_BI19_REPLY", "PERSON", "PERSON",
      "MATCH (a:PERSON)<-[replyCreator:HASCREATOR]-(reply:COMMENT)"
      "-[replyEdge:REPLYOF]->(message:COMMENT:POST)"
      "-[messageCreator:HASCREATOR]->(b:PERSON)",
      "a", "b", {"HASCREATOR", "REPLYOF"},
      "Canonical reply count state only; ROUND/SQRT finalization and "
      "MANY_MANY KNOWS carrier are not claimed as supported.",
      {{"HASCREATOR", "reply", "replyCreator", "a", "COMMENT", "PERSON"},
       {"HASCREATOR", "message", "messageCreator", "b", "", "PERSON"},
       {"REPLYOF", "reply", "replyEdge", "message", "COMMENT", ""}}));
  result.push_back(derivedCountCase(
      "bi20_shared_school_count", "bi20", "VERIFY_BI20_SCHOOL", "PERSON",
      "PERSON",
      "MATCH (a:PERSON)-[studyA:STUDYAT]->(university:ORGANISATION)"
      "<-[studyB:STUDYAT]-(b:PERSON) WHERE a.id < b.id",
      "a", "b", {"STUDYAT"},
      "Canonical shared-school witness count. MIN of class-year distance "
      "and floating KNOWS weights remain unsupported.",
      {{"STUDYAT", "a", "studyA", "university", "PERSON", "ORGANISATION"}}));
  result.push_back(likeIdSumCase());
  return result;
}

}  // namespace

const std::vector<BiCase>& allCases() {
  static const auto cases = makeCases();
  return cases;
}

}  // namespace bi_verify
