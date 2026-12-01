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
#include "framework/spec_builders.h"
#include "framework/workload_specs.h"

namespace inc_test {
namespace {
using namespace spec_builders;

EdgeGroup locatedIn() {
  return group("ISLOCATEDIN",
               {edge("PERSON", "ISLOCATEDIN", "PLACE", {"creationDate"})});
}

EdgeGroup isPartOf() {
  return group("ISPARTOF", {edge("PLACE", "ISPARTOF", "PLACE")});
}

EdgeGroup replyOf() {
  return group("REPLYOF",
               {edge("COMMENT", "REPLYOF", "COMMENT", {"creationDate"}),
                edge("COMMENT", "REPLYOF", "POST", {"creationDate"})});
}

EdgeGroup likes() {
  return group("LIKES", {edge("PERSON", "LIKES", "COMMENT", {"creationDate"}),
                         edge("PERSON", "LIKES", "POST", {"creationDate"})});
}

EdgeGroup knows() {
  return group("KNOWS", {edge("PERSON", "KNOWS", "PERSON", {"creationDate"})});
}

EdgeGroup bi14Knows() {
  auto result = knows();
  for (int i = 1; i <= 4; ++i)
    for (const auto& direction : {"fwd", "rev"})
      result.variants.front().property_defaults.emplace(
          "bi14_case" + std::to_string(i) + "_" + direction, "0");
  return result;
}

EdgeGroup hasCreator() {
  return group("HASCREATOR",
               {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"}),
                edge("POST", "HASCREATOR", "PERSON", {"creationDate"})});
}

}  // namespace

std::vector<IndexSpec> biIndexSpecs() {
  const std::vector<std::string> root_post_snapshot = {
      "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
      "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"};

  std::vector<IndexSpec> specs = {
      {"bi3",
       {"MATCH (p:PERSON) RETURN p.id, p.countryName",
        "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
        "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"},
       {withFillTargets(locatedIn(), {"PERSON(countryName)"}),
        withFillTargets(isPartOf(), {"PERSON(countryName)"}),
        withFillTargets(replyOf(), {"ROOT_POST()"})}},
      {"bi4",
       // index/bi/bi4/index.cypher defines only BI4_FORUM_COUNTRY_MEMBERS
       // (forum -> member -> city -> country); its message counts read the
       // shared ROOT_POST index of bi3.
       {"MATCH (f:FORUM)-[e:BI4_FORUM_COUNTRY_MEMBERS]->(c:PLACE) "
        "RETURN f.id, c.id, e.memberCount"},
       {withFillTargets(group("HASMEMBER_FORUM_PERSON", {edge("FORUM", "HASMEMBER", "PERSON", {"creationDate"})}),
                        {"BI4_FORUM_COUNTRY_MEMBERS()"}),
        withFillTargets(locatedIn(), {"BI4_FORUM_COUNTRY_MEMBERS()"}),
        withFillTargets(isPartOf(), {"BI4_FORUM_COUNTRY_MEMBERS()"})}},
      {"bi5",
       {"MATCH (m:COMMENT) RETURN m.id, m.likeCount, m.replyCount",
        "MATCH (m:POST) RETURN m.id, m.likeCount, m.replyCount"},
       {withFillTargets(likes(), {"COMMENT(likeCount)", "POST(likeCount)"}),
        withFillTargets(replyOf(),
                        {"COMMENT(replyCount)", "POST(replyCount)"})}},
      {"bi6",
       {"MATCH (p:PERSON) RETURN p.id, p.likeCount"},
       {withFillTargets(group("LIKES_POST", {edge("PERSON", "LIKES", "POST",
                                                  {"creationDate"})}),
                        {"PERSON(likeCount)"}),
        withFillTargets(
            group("LIKES_COMMENT",
                  {edge("PERSON", "LIKES", "COMMENT", {"creationDate"})}),
            {"PERSON(likeCount)"}),
        withFillTargets(
            group("HASCREATOR_POST",
                  {edge("POST", "HASCREATOR", "PERSON", {"creationDate"})}),
            {"PERSON(likeCount)"}),
        withFillTargets(
            group("HASCREATOR_COMMENT",
                  {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"})}),
            {"PERSON(likeCount)"})}},
      {"bi9",
       root_post_snapshot,
       {withFillTargets(replyOf(), {"ROOT_POST()"})}},
      {"bi13",
       {"MATCH (p:PERSON) RETURN p.id, p.bi13MessageCount"},
       {withFillTargets(
            group("HASCREATOR_POST",
                  {edge("POST", "HASCREATOR", "PERSON", {"creationDate"})}),
            {"PERSON(bi13MessageCount)"}),
        withFillTargets(
            group("HASCREATOR_COMMENT",
                  {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"})}),
            {"PERSON(bi13MessageCount)"})}},
      {"bi14a",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) RETURN a.id, b.id, "
        "e.bi14_case1_fwd, e.bi14_case1_rev, e.bi14_case2_fwd, "
        "e.bi14_case2_rev, e.bi14_case3_fwd, e.bi14_case3_rev, "
        "e.bi14_case4_fwd, e.bi14_case4_rev"},
       {withFillTargets(hasCreator(),
                        {"KNOWS(bi14_case1_fwd)", "KNOWS(bi14_case1_rev)",
                         "KNOWS(bi14_case2_fwd)", "KNOWS(bi14_case2_rev)",
                         "KNOWS(bi14_case3_fwd)", "KNOWS(bi14_case3_rev)",
                         "KNOWS(bi14_case4_fwd)", "KNOWS(bi14_case4_rev)"}),
        withFillTargets(replyOf(),
                        {"KNOWS(bi14_case1_fwd)", "KNOWS(bi14_case1_rev)",
                         "KNOWS(bi14_case2_fwd)", "KNOWS(bi14_case2_rev)"}),
        withFillTargets(likes(),
                        {"KNOWS(bi14_case3_fwd)", "KNOWS(bi14_case3_rev)",
                         "KNOWS(bi14_case4_fwd)", "KNOWS(bi14_case4_rev)"}),
        withFillTargets(bi14Knows(),
                        {"KNOWS(bi14_case1_fwd)", "KNOWS(bi14_case1_rev)",
                         "KNOWS(bi14_case2_fwd)", "KNOWS(bi14_case2_rev)",
                         "KNOWS(bi14_case3_fwd)", "KNOWS(bi14_case3_rev)",
                         "KNOWS(bi14_case4_fwd)", "KNOWS(bi14_case4_rev)"})}},
  };
  for (auto& spec : specs) {
    if (spec.name == "bi3") {
      spec.cleanup_queries = {"ALTER TABLE PERSON DROP IF EXISTS countryName",
                              "DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec.name == "bi4") {
      spec.cleanup_queries = {"DROP TABLE IF EXISTS BI4_MESSAGE_COUNT",
                              "DROP TABLE IF EXISTS BI4_FORUM_COUNTRY_MEMBERS",
                              "DROP TABLE IF EXISTS ROOT_POST",
                              "ALTER TABLE PERSON DROP IF EXISTS countryName"};
    } else if (spec.name == "bi5") {
      spec.cleanup_queries = {"ALTER TABLE COMMENT DROP IF EXISTS likeCount",
                              "ALTER TABLE COMMENT DROP IF EXISTS replyCount",
                              "ALTER TABLE POST DROP IF EXISTS likeCount",
                              "ALTER TABLE POST DROP IF EXISTS replyCount"};
    } else if (spec.name == "bi6") {
      spec.cleanup_queries = {"ALTER TABLE PERSON DROP IF EXISTS likeCount"};
    } else if (spec.name == "bi13") {
      spec.cleanup_queries = {
          "ALTER TABLE PERSON DROP IF EXISTS bi13MessageCount"};
    } else if (spec.name == "bi9") {
      spec.cleanup_queries = {"DROP TABLE IF EXISTS ROOT_POST"};
    } else if (spec.name == "bi14a") {
      spec.cleanup_queries = {
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_fwd",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_rev",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_fwd",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_rev",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_fwd",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_rev",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_fwd",
          "ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_rev"};
    }
  }
  const auto person_count = [](const std::string& column) {
    return "MATCH (p:PERSON) RETURN p.id, p." + column;
  };
  const auto tag_count = [](const std::string& column) {
    return "MATCH (t:TAG) RETURN t.id, t." + column;
  };
  const auto knows_count = [](const std::string& columns) {
    return "MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) RETURN a.id, b.id, " + columns;
  };
  auto has_tag_comment = [] {
    return group("HASTAG_COMMENT", {edge("COMMENT", "HASTAG", "TAG", {"creationDate"})});
  };
  auto has_tag_post = [] {
    return group("HASTAG_POST", {edge("POST", "HASTAG", "TAG", {"creationDate"})});
  };
  auto creator_comment = [] {
    return group("HASCREATOR_COMMENT", {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"})});
  };
  auto creator_post = [] {
    return group("HASCREATOR_POST", {edge("POST", "HASCREATOR", "PERSON", {"creationDate"})});
  };
  auto reply_comment = [] {
    return group("REPLYOF_COMMENT", {edge("COMMENT", "REPLYOF", "COMMENT", {"creationDate"})});
  };
  auto reply_post = [] {
    return group("REPLYOF_POST", {edge("COMMENT", "REPLYOF", "POST", {"creationDate"})});
  };
  auto located = [] {
    return group("ISLOCATEDIN_PERSON_PLACE", {edge("PERSON", "ISLOCATEDIN", "PLACE", {"creationDate"})});
  };
  auto part_of = [] {
    return group("ISPARTOF_PLACE_PLACE", {edge("PLACE", "ISPARTOF", "PLACE")});
  };
  const std::vector<std::string> root_snapshot = {
      "MATCH (m:COMMENT)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id",
      "MATCH (m:POST)-[:ROOT_POST]->(p:POST) RETURN m.id, p.id"};
  specs.push_back({"bi2", {tag_count("bi2Window1MessageCount"), tag_count("bi2Window2MessageCount")},
      {withFillTargets(has_tag_comment(), {"TAG(bi2Window1MessageCount)", "TAG(bi2Window2MessageCount)"}),
       withFillTargets(has_tag_post(), {"TAG(bi2Window1MessageCount)", "TAG(bi2Window2MessageCount)"})},
      dropProperties({{"TAG", "bi2Window1MessageCount"}, {"TAG", "bi2Window2MessageCount"}})});
  specs.push_back({"bi8", {person_count("bi8MessageCount")},
      {withFillTargets(creator_comment(), {"PERSON(bi8MessageCount)"}),
       withFillTargets(creator_post(), {"PERSON(bi8MessageCount)"}),
       withFillTargets(has_tag_comment(), {"PERSON(bi8MessageCount)"}),
       withFillTargets(has_tag_post(), {"PERSON(bi8MessageCount)"})},
      dropProperties({{"PERSON", "bi8MessageCount"}})});
  specs.push_back({"bi10", {person_count("countryName")},
      {withFillTargets(located(), {"PERSON(countryName)"}),
       withFillTargets(part_of(), {"PERSON(countryName)"})},
      dropProperties({{"PERSON", "countryName"}})});
  specs.push_back({"bi11", {"MATCH (p:PERSON)-[:BI_PERSON_COUNTRY]->(c:PLACE) RETURN p.id, c.id"},
      {withFillTargets(located(), {"BI_PERSON_COUNTRY()"}),
       withFillTargets(part_of(), {"BI_PERSON_COUNTRY()"})},
      dropTables({"BI_PERSON_COUNTRY"})});
  specs.push_back({"bi12", {person_count("bi12MessageCount")},
      {withFillTargets(creator_comment(), {"PERSON(bi12MessageCount)"}),
       withFillTargets(creator_post(), {"PERSON(bi12MessageCount)"}),
       withFillTargets(reply_comment(), {"PERSON(bi12MessageCount)"}),
       withFillTargets(reply_post(), {"PERSON(bi12MessageCount)"})},
      dropProperties({{"PERSON", "bi12MessageCount"}})});
  auto bi15_knows = knows();
  bi15_knows.name = "KNOWS_PERSON_PERSON";
  bi15_knows.variants.front().property_defaults.emplace("windowInteractionSum", "0.0");
  specs.push_back({"bi15", {knows_count("e.windowInteractionSum")},
      {withFillTargets(bi15_knows, {"KNOWS(windowInteractionSum)"}),
       withFillTargets(creator_comment(), {"KNOWS(windowInteractionSum)"}),
       withFillTargets(creator_post(), {"KNOWS(windowInteractionSum)"}),
       withFillTargets(reply_comment(), {"KNOWS(windowInteractionSum)"}),
       withFillTargets(reply_post(), {"KNOWS(windowInteractionSum)"}),
       withFillTargets(group("CONTAINEROF_FORUM_POST", {edge("FORUM", "CONTAINEROF", "POST", {"creationDate"})}), {"KNOWS(windowInteractionSum)"})},
      dropProperties({{"KNOWS", "windowInteractionSum"}})});
  specs.push_back({"bi16", {person_count("bi16MessageCountA"), person_count("bi16MessageCountB")},
      {withFillTargets(creator_comment(), {"PERSON(bi16MessageCountA)", "PERSON(bi16MessageCountB)"}),
       withFillTargets(creator_post(), {"PERSON(bi16MessageCountA)", "PERSON(bi16MessageCountB)"}),
       withFillTargets(has_tag_comment(), {"PERSON(bi16MessageCountA)", "PERSON(bi16MessageCountB)"}),
       withFillTargets(has_tag_post(), {"PERSON(bi16MessageCountA)", "PERSON(bi16MessageCountB)"})},
      dropProperties({{"PERSON", "bi16MessageCountA"}, {"PERSON", "bi16MessageCountB"}})});
  specs.push_back({"bi17", root_snapshot,
      {withFillTargets(reply_comment(), {"ROOT_POST()"}),
       withFillTargets(reply_post(), {"ROOT_POST()"})},
      dropTables({"ROOT_POST"})});
  auto bi19_knows = knows();
  bi19_knows.name = "KNOWS_PERSON_PERSON";
  for (const auto& column : {"biWeightedReplyForward", "biWeightedPostReplyForward", "biWeightedReplyReverse", "biWeightedPostReplyReverse"})
    bi19_knows.variants.front().property_defaults.emplace(column, "0");
  const std::vector<std::string> bi19_targets = {
      "KNOWS(biWeightedReplyForward,biWeightedPostReplyForward)",
      "KNOWS(biWeightedReplyReverse,biWeightedPostReplyReverse)"};
  specs.push_back({"bi19", {knows_count("e.biWeightedReplyForward, e.biWeightedPostReplyForward, e.biWeightedReplyReverse, e.biWeightedPostReplyReverse")},
      {withFillTargets(bi19_knows, bi19_targets),
       withFillTargets(creator_comment(), bi19_targets),
       withFillTargets(creator_post(), bi19_targets),
       withFillTargets(reply_comment(), bi19_targets),
       withFillTargets(reply_post(), bi19_targets)},
      dropProperties({{"KNOWS", "biWeightedReplyForward"}, {"KNOWS", "biWeightedPostReplyForward"},
                      {"KNOWS", "biWeightedReplyReverse"}, {"KNOWS", "biWeightedPostReplyReverse"}})});
  auto bi20_knows = knows();
  bi20_knows.name = "KNOWS_PERSON_PERSON";
  bi20_knows.variants.front().property_defaults.emplace("bi20StudyPairCount", "0");
  bi20_knows.variants.front().property_defaults.emplace("bi20MinYearGap", "0.0");
  specs.push_back({"bi20", {knows_count("e.bi20StudyPairCount, e.bi20MinYearGap")},
      {withFillTargets(bi20_knows, {"KNOWS(bi20StudyPairCount,bi20MinYearGap)"}),
       withFillTargets(group("STUDYAT_PERSON_ORGANISATION", {edge("PERSON", "STUDYAT", "ORGANISATION", {"classYear", "creationDate"})}),
                       {"KNOWS(bi20StudyPairCount,bi20MinYearGap)"})},
      dropProperties({{"KNOWS", "bi20StudyPairCount"}, {"KNOWS", "bi20MinYearGap"}})});
  // Exp-1 indexes of the experiment package that the older specs did not cover:
  // BI4 per-(forum, person) message count over ROOT_POST, BI9 post creator columns,
  // BI11 same-country KNOWS edges and BI17 message -> forum of its root post. Each
  // spec updates every physical edge table its pattern reads; definitions are
  // <NEUG_BI_INDEX_ROOT>/<name>/index.cypher (BI4's also builds ROOT_POST, untimed).
  auto contained = [] {
    return group("CONTAINEROF_FORUM_POST", {edge("FORUM", "CONTAINEROF", "POST", {"creationDate"})});
  };
  specs.push_back({"bi4m", {"MATCH (f:FORUM)-[e:BI4_MESSAGE_COUNT]->(p:PERSON) RETURN f.id, p.id, e.messageCount"},
      {withFillTargets(contained(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(reply_comment(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(reply_post(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(creator_comment(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(creator_post(), {"BI4_MESSAGE_COUNT()"})},
      dropTables({"BI4_MESSAGE_COUNT", "ROOT_POST"})});
  specs.push_back({"bi9p", {"MATCH (p:POST) RETURN p.id, p.creatorId, p.creatorFirstName, p.creatorLastName"},
      {withFillTargets(creator_post(), {"POST(creatorId,creatorFirstName,creatorLastName)"})},
      dropProperties({{"POST", "creatorId"}, {"POST", "creatorFirstName"}, {"POST", "creatorLastName"}})});
  auto sck_knows = knows();
  sck_knows.name = "KNOWS_PERSON_PERSON";
  specs.push_back({"bi11s", {"MATCH (a:PERSON)-[e:BI11_SAME_COUNTRY_KNOWS]->(b:PERSON) RETURN a.id, b.id, e.creationDate"},
      {withFillTargets(sck_knows, {"BI11_SAME_COUNTRY_KNOWS()"}),
       withFillTargets(located(), {"BI11_SAME_COUNTRY_KNOWS()"}),
       withFillTargets(part_of(), {"BI11_SAME_COUNTRY_KNOWS()"})},
      dropTables({"BI11_SAME_COUNTRY_KNOWS"})});
  specs.push_back({"bi17f", {"MATCH (m:COMMENT)-[:ROOT_FORUM]->(f:FORUM) RETURN m.id, f.id",
                             "MATCH (m:POST)-[:ROOT_FORUM]->(f:FORUM) RETURN m.id, f.id"},
      {withFillTargets(reply_comment(), {"ROOT_FORUM()"}),
       withFillTargets(reply_post(), {"ROOT_FORUM()"}),
       withFillTargets(contained(), {"ROOT_FORUM()"})},
      dropTables({"ROOT_FORUM"})});
  // Exp-4 BI4 session as run for the paper: one FILL session over ROOT_POST,
  // BI4_FORUM_COUNTRY_MEMBERS and BI4_MESSAGE_COUNT (index/bi/bi4c). REPLYOF
  // reaches BI4_MESSAGE_COUNT through ROOT_POST, which BI3 already reports, so
  // ROOT_POST is not a timed target here. Exp-1 keeps index/bi/bi4.
  specs.push_back({"bi4c",
      {"MATCH (f:FORUM)-[e:BI4_FORUM_COUNTRY_MEMBERS]->(c:PLACE) RETURN f.id, c.id, e.memberCount",
       "MATCH (f:FORUM)-[e:BI4_MESSAGE_COUNT]->(p:PERSON) RETURN f.id, p.id, e.messageCount"},
      {withFillTargets(group("HASMEMBER_FORUM_PERSON", {edge("FORUM", "HASMEMBER", "PERSON", {"creationDate"})}),
                       {"BI4_FORUM_COUNTRY_MEMBERS()"}),
       withFillTargets(locatedIn(), {"BI4_FORUM_COUNTRY_MEMBERS()"}),
       withFillTargets(isPartOf(), {"BI4_FORUM_COUNTRY_MEMBERS()"}),
       withFillTargets(contained(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(group("REPLYOF_COMMENT_COMMENT", {edge("COMMENT", "REPLYOF", "COMMENT", {"creationDate"})}),
                       {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(group("REPLYOF_COMMENT_POST", {edge("COMMENT", "REPLYOF", "POST", {"creationDate"})}),
                       {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(creator_comment(), {"BI4_MESSAGE_COUNT()"}),
       withFillTargets(creator_post(), {"BI4_MESSAGE_COUNT()"})},
      dropTables({"BI4_MESSAGE_COUNT", "BI4_FORUM_COUNTRY_MEMBERS", "ROOT_POST"})});
  // Keep physical edge tables separate so each ratio has one unambiguous input.
  for (auto& spec : specs) {
    std::vector<EdgeGroup> physical_groups;
    for (const auto& group : spec.edge_groups) {
      if (group.variants.size() == 1) {
        physical_groups.push_back(group);
        continue;
      }
      for (const auto& variant : group.variants) {
        auto physical = group;
        physical.name += "_" + variant.source_label + "_" + variant.destination_label;
        physical.variants = {variant};
        if (spec.name == "bi5") {
          const auto target = variant.destination_label +
              (group.name == "LIKES" ? "(likeCount)" : "(replyCount)");
          physical.fill_targets = {target};
        }
        physical_groups.push_back(std::move(physical));
      }
    }
    spec.edge_groups = std::move(physical_groups);
  }
  return specs;
}

}  // namespace inc_test
