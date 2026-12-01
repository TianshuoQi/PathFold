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
#pragma once
#include <cctype>
#include <string>
#include <string_view>
#include <vector>
#include "neug/generated/proto/plan/physical.pb.h"

namespace neug::execution::detail {
// Compare whole compiler inputs at token boundaries. Literals keep their exact
// spelling; whitespace/comments cannot hide extra predicates or aggregates.
inline std::vector<std::string> source_tokens(std::string_view query) {
  std::vector<std::string> result;
  for (size_t i = 0; i < query.size();) {
    if (std::isspace(static_cast<unsigned char>(query[i]))) {
      ++i;
      continue;
    }
    if (query.substr(i, 2) == "//") {
      auto end = query.find('\n', i + 2);
      i = end == query.npos ? query.size() : end;
      continue;
    }
    if (query.substr(i, 2) == "/*") {
      auto end = query.find("*/", i + 2);
      if (end == query.npos)
        return {"<unterminated comment>"};
      i = end + 2;
      continue;
    }
    const auto start = i;
    if (query[i] == '\'' || query[i] == '"' || query[i] == '`') {
      const char quote = query[i++];
      bool closed = false;
      while (i < query.size()) {
        if (query[i] == '\\') {
          i += 2;
          continue;
        }
        if (query[i++] != quote)
          continue;
        if (i < query.size() && query[i] == quote) {
          ++i;
          continue;
        }
        closed = true;
        break;
      }
      if (!closed)
        return {"<unterminated literal>"};
      result.emplace_back(query.substr(start, i - start));
    } else if (std::isalnum(static_cast<unsigned char>(query[i])) ||
               query[i] == '_') {
      while (i < query.size() &&
             (std::isalnum(static_cast<unsigned char>(query[i])) ||
              query[i] == '_'))
        ++i;
      std::string token(query.substr(start, i - start));
      for (auto& c : token)
        c = std::toupper(static_cast<unsigned char>(c));
      result.push_back(std::move(token));
    } else {
      result.emplace_back(query.substr(i++, 1));
    }
  }
  if (!result.empty() && result.back() == ";")
    result.pop_back();
  return result;
}
inline bool exact_fill_source(const physical::PhysicalPlan& plan,
                              std::string_view source) {
  return !plan.origin_query().empty() &&
         source_tokens(plan.origin_query()) == source_tokens(source);
}
}  // namespace neug::execution::detail
