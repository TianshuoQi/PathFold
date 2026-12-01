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
#include "framework/workloads/bi/validation.h"

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdlib>
#include <iostream>
#include <set>
#include <stdexcept>
#include <unordered_map>
#include <unordered_set>

namespace inc_test::bi {

std::string bi13EndDate() {
  const char* env = std::getenv("NEUG_BI13_END_DATE");
  const std::string date = env ? env : "2012-11-11";
  if (date.size() != 10 || date[4] != '-' || date[7] != '-')
    throw std::runtime_error("NEUG_BI13_END_DATE must be YYYY-MM-DD");
  for (size_t i = 0; i < date.size(); ++i)
    if (i != 4 && i != 7 && !std::isdigit(static_cast<unsigned char>(date[i])))
      throw std::runtime_error("Invalid BI13 endDate");
  (void) neug::DateTime(date + " 00:00:00");
  return date;
}

bool validateIndependentCounts(neug::NeugDB& db, const IndexSpec& spec,
                               const std::string& stage) {
  if (spec.name != "bi3" && spec.name != "bi4" && spec.name != "bi4c" && spec.name != "bi5" && spec.name != "bi6" && spec.name != "bi13" &&
      spec.name != "bi14a")
    return true;
  auto& graph = db.graph();
  const auto& schema = db.schema();
  const auto person = schema.get_vertex_label_id("PERSON");
  size_t checked = 0, mismatches = 0;
  auto compare = [&](neug::label_t label, neug::vid_t vertex,
                     const std::string& property, int64_t expected) {
    const auto propId =
        schema.get_vertex_schema(label)->get_property_index(property);
    const auto value =
        graph.GetVertexPropertyColumn(label, propId)->get_prop(vertex);
    ++checked;
    if (value.type() != neug::DataTypeId::kInt64 ||
        value.as_int64() != expected) {
      if (++mismatches <= 10)
        std::cerr << "ORACLE mismatch " << stage
                  << " label=" << schema.get_vertex_label_name(label)
                  << " vid=" << vertex << " expected=" << expected << std::endl;
    }
  };
  if (spec.name == "bi3") {
    const auto place = schema.get_vertex_label_id("PLACE");
    const auto locations = graph.GetGenericOutgoingGraphView(
        person, place, schema.get_edge_label_id("ISLOCATEDIN"), 0);
    const auto parents = graph.GetGenericOutgoingGraphView(
        place, place, schema.get_edge_label_id("ISPARTOF"), 0);
    const auto names = graph.GetVertexPropertyColumn(
        place, schema.get_vertex_schema(place)->get_property_index("name"));
    const auto actual = graph.GetVertexPropertyColumn(
        person, schema.get_vertex_schema(person)->get_property_index("countryName"));
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t p) {
      std::string expected;
      size_t witnesses = 0;
      for (auto city : locations.get_edges(p))
        for (auto country : parents.get_edges(city)) {
          expected = std::string(names->get_prop(country).as_string_view());
          ++witnesses;
        }
      const auto value = actual->get_prop(p);
      ++checked;
      if (witnesses > 1 || value.type() != neug::DataTypeId::kVarchar ||
          value.as_string_view() != expected) {
        if (++mismatches <= 10)
          std::cerr << "ORACLE mismatch " << stage << " countryName vid=" << p
                    << " expected=" << expected << std::endl;
      }
    });
  } else if (spec.name == "bi4" || spec.name == "bi4c") {
    const auto forum = schema.get_vertex_label_id("FORUM");
    const auto place = schema.get_vertex_label_id("PLACE");
    const auto member = schema.get_edge_label_id("HASMEMBER");
    const auto location = schema.get_edge_label_id("ISLOCATEDIN");
    const auto part_of = schema.get_edge_label_id("ISPARTOF");
    const auto target = schema.get_edge_label_id("BI4_FORUM_COUNTRY_MEMBERS");
    const auto members = graph.GetGenericOutgoingGraphView(forum, person, member, 0);
    const auto locations = graph.GetGenericOutgoingGraphView(person, place, location, 0);
    const auto countries = graph.GetGenericOutgoingGraphView(place, place, part_of, 0);
    const auto materialized = graph.GetGenericOutgoingGraphView(forum, place, target, 0);
    const auto values = graph.GetEdgeDataAccessor(forum, place, target, "memberCount");
    std::unordered_map<neug::vid_t, std::vector<neug::vid_t>> person_countries;
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t p) {
      auto& rows = person_countries[p];
      for (auto city : locations.get_edges(p))
        for (auto country : countries.get_edges(city))
          rows.push_back(country);
    });
    graph.GetVertexSet(forum, 0).foreach_vertex([&](neug::vid_t f) {
      std::unordered_map<neug::vid_t, int64_t> expected;
      for (auto p : members.get_edges(f))
        for (auto country : person_countries[p])
          ++expected[country];
      const auto actual = materialized.get_edges(f);
      for (auto it = actual.begin(); it != actual.end(); ++it) {
        const auto found = expected.find(it.get_vertex());
        const auto count = found == expected.end() ? 0 : found->second;
        const auto value = values.get_data(it);
        ++checked;
        if (!count || value.type() != neug::DataTypeId::kInt64 || value.as_int64() != count) {
          if (++mismatches <= 10)
            std::cerr << "ORACLE mismatch " << stage << " BI4_FORUM_COUNTRY_MEMBERS "
                      << f << "->" << it.get_vertex() << " expected=" << count << std::endl;
        }
        if (found != expected.end()) expected.erase(found);
      }
      for (const auto& [country, count] : expected) {
        ++checked;
        if (++mismatches <= 10)
          std::cerr << "ORACLE mismatch " << stage
                    << " missing BI4_FORUM_COUNTRY_MEMBERS " << f << "->" << country
                    << " expected=" << count << std::endl;
      }
    });
  } else if (spec.name == "bi14a") {
    const auto knows = schema.get_edge_label_id("KNOWS");
    const auto creator = schema.get_edge_label_id("HASCREATOR");
    const auto reply = schema.get_edge_label_id("REPLYOF");
    const auto likes = schema.get_edge_label_id("LIKES");
    const auto post = schema.get_vertex_label_id("POST");
    const auto comment = schema.get_vertex_label_id("COMMENT");
    auto key = [](neug::vid_t a, neug::vid_t b) {
      return (uint64_t(a) << 32) | b;
    };
    const auto friendships =
        graph.GetGenericOutgoingGraphView(person, person, knows, 0);
    std::unordered_map<uint64_t, int64_t> multiplicity;
    std::unordered_map<uint64_t, std::array<int64_t, 2>> contributions;
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t a) {
      for (auto b : friendships.get_edges(a)) {
        ++multiplicity[key(a, b)];
        contributions.try_emplace(key(a, b), std::array<int64_t, 2>{0, 0});
        contributions.try_emplace(key(b, a), std::array<int64_t, 2>{0, 0});
      }
    });
    const auto commentAuthors =
        graph.GetGenericOutgoingGraphView(comment, person, creator, 0);
    for (const auto message : {comment, post}) {
      const auto targetAuthors =
          graph.GetGenericOutgoingGraphView(message, person, creator, 0);
      const auto replies =
          graph.GetGenericOutgoingGraphView(comment, message, reply, 0);
      graph.GetVertexSet(comment, 0).foreach_vertex([&](neug::vid_t c) {
        auto authors = commentAuthors.get_edges(c);
        for (auto a = authors.begin(); a != authors.end(); ++a)
          for (auto m : replies.get_edges(c)) {
            auto targets = targetAuthors.get_edges(m);
            for (auto b = targets.begin(); b != targets.end(); ++b) {
              if (message == comment && m == c &&
                  a.get_offset() == b.get_offset())
                continue;
              auto found =
                  contributions.find(key(a.get_vertex(), b.get_vertex()));
              if (found != contributions.end())
                ++found->second[0];
            }
          }
      });
      const auto liked =
          graph.GetGenericOutgoingGraphView(person, message, likes, 0);
      graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t a) {
        for (auto m : liked.get_edges(a))
          for (auto b : targetAuthors.get_edges(m)) {
            auto found = contributions.find(key(a, b));
            if (found != contributions.end())
              ++found->second[1];
          }
      });
    }
    std::vector<neug::EdgeDataAccessor> columns;
    for (int c = 1; c <= 4; ++c)
      for (const auto* d : {"fwd", "rev"})
        columns.push_back(graph.GetEdgeDataAccessor(
            person, person, knows, "bi14_case" + std::to_string(c) + "_" + d));
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t a) {
      auto adjacent = friendships.get_edges(a);
      for (auto it = adjacent.begin(); it != adjacent.end(); ++it) {
        const auto b = it.get_vertex();
        const auto& fwd = contributions.at(key(a, b));
        const auto& rev = contributions.at(key(b, a));
        const std::array<int64_t, 8> expected = {
            fwd[0], rev[0], rev[0], fwd[0], fwd[1], rev[1], rev[1], fwd[1]};
        for (size_t i = 0; i < expected.size(); ++i) {
          ++checked;
          const auto actual = columns[i].get_data(it);
          if (actual.type() != neug::DataTypeId::kInt64 ||
              actual.as_int64() != expected[i] * multiplicity.at(key(a, b))) {
            if (++mismatches <= 10)
              std::cerr << "ORACLE mismatch " << stage << " KNOWS " << a << "->"
                        << b << " column=" << i << " expected="
                        << expected[i] * multiplicity.at(key(a, b))
                        << " actual=" << actual.to_string() << std::endl;
          }
        }
      }
    });
  } else if (spec.name == "bi5") {
    const auto likes = schema.get_edge_label_id("LIKES");
    const auto replies = schema.get_edge_label_id("REPLYOF");
    const auto comment = schema.get_vertex_label_id("COMMENT");
    for (const auto& name : {"POST", "COMMENT"}) {
      const auto message = schema.get_vertex_label_id(name);
      const auto incoming_likes = graph.GetGenericIncomingGraphView(message, person, likes, 0);
      const auto incoming_replies = graph.GetGenericIncomingGraphView(message, comment, replies, 0);
      graph.GetVertexSet(message, 0).foreach_vertex([&](neug::vid_t vertex) {
        int64_t like_count = 0, reply_count = 0;
        for (auto unused : incoming_likes.get_edges(vertex)) { (void) unused; ++like_count; }
        for (auto unused : incoming_replies.get_edges(vertex)) { (void) unused; ++reply_count; }
        compare(message, vertex, "likeCount", like_count);
        compare(message, vertex, "replyCount", reply_count);
      });
    }
  } else if (spec.name == "bi6") {
    const auto likes = schema.get_edge_label_id("LIKES");
    const auto creator = schema.get_edge_label_id("HASCREATOR");
    std::unordered_map<neug::vid_t, int64_t> counts;
    for (const auto& name : {"POST", "COMMENT"}) {
      const auto message = schema.get_vertex_label_id(name);
      const auto incoming =
          graph.GetGenericIncomingGraphView(message, person, likes, 0);
      const auto authors =
          graph.GetGenericOutgoingGraphView(message, person, creator, 0);
      graph.GetVertexSet(message, 0).foreach_vertex([&](neug::vid_t vertex) {
        int64_t contributions = 0;
        for (auto unused : incoming.get_edges(vertex)) {
          (void) unused;
          ++contributions;
        }
        // COUNT(liker) counts every LIKES/HASCREATOR path, including
        // multiplicity from parallel relationships on either side.
        if (contributions != 0)
          for (auto author : authors.get_edges(vertex))
            counts[author] += contributions;
      });
    }
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t vertex) {
      const auto found = counts.find(vertex);
      compare(person, vertex, "likeCount",
              found == counts.end() ? 0 : found->second);
    });
  } else {
    const auto creator = schema.get_edge_label_id("HASCREATOR");
    const auto cutoff = neug::DateTime(bi13EndDate() + " 00:00:00");
    const auto post = schema.get_vertex_label_id("POST");
    const auto comment = schema.get_vertex_label_id("COMMENT");
    const auto postDate = graph.GetVertexPropertyColumn(
        post,
        schema.get_vertex_schema(post)->get_property_index("creationDate"));
    const auto commentDate = graph.GetVertexPropertyColumn(
        comment,
        schema.get_vertex_schema(comment)->get_property_index("creationDate"));
    const auto posts =
        graph.GetGenericIncomingGraphView(person, post, creator, 0);
    const auto comments =
        graph.GetGenericIncomingGraphView(person, comment, creator, 0);
    graph.GetVertexSet(person, 0).foreach_vertex([&](neug::vid_t vertex) {
      int64_t expected = 0;
      for (auto message : posts.get_edges(vertex))
        expected += postDate->get_prop(message).as_datetime() < cutoff;
      for (auto message : comments.get_edges(vertex))
        expected += commentDate->get_prop(message).as_datetime() < cutoff;
      compare(person, vertex, "bi13MessageCount", expected);
    });
  }
  std::cout << "ORACLE " << spec.name << ' ' << stage << " checked=" << checked
            << " mismatches=" << mismatches << std::endl;
  return mismatches == 0;
}

}  // namespace inc_test::bi
