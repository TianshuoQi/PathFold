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
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <rapidjson/document.h>
#include "neug/utils/degree_statistics_limits.h"

namespace neug::tools {
inline std::optional<DegreeStatisticsLimits> statisticsCollectionLimits(
    const rapidjson::Value& job) {
  if (!job.IsObject()) throw std::invalid_argument("Job must be an object");
  const rapidjson::Value* requested = nullptr;
  for (auto member = job.MemberBegin(); member != job.MemberEnd(); ++member) {
    const std::string name(member->name.GetString(), member->name.GetStringLength());
    if (name != "statistics_collection_limits") continue;
    if (requested) throw std::invalid_argument("Duplicate statistics_collection_limits option");
    requested = &member->value;
  }
  if (!requested) return std::nullopt;
  if (!requested->IsObject())
    throw std::invalid_argument("statistics_collection_limits must be an object");
  DegreeStatisticsLimits limits;
  std::set<std::string> seen;
  for (auto member = requested->MemberBegin(); member != requested->MemberEnd(); ++member) {
    const std::string name(member->name.GetString(), member->name.GetStringLength());
    if (!seen.insert(name).second)
      throw std::invalid_argument("Duplicate statistics_collection_limits field: " + name);
    uint64_t* target = nullptr;
    if (name == "vertex_slots") target = &limits.vertex_slots;
    else if (name == "edge_visits") target = &limits.edge_visits;
    else if (name == "pair_vertex_visits") target = &limits.pair_vertex_visits;
    else if (name == "property_vertex_visits") target = &limits.property_vertex_visits;
    else if (name == "property_max_distinct_values") target = &limits.property_max_distinct_values;
    else throw std::invalid_argument("Unknown statistics_collection_limits field: " + name);
    if (!member->value.IsUint64())
      throw std::invalid_argument("statistics_collection_limits." + name + " must be uint64");
    *target = member->value.GetUint64();
  }
  return limits;
}
inline rapidjson::Value statisticsCollectionLimitsJson(
    const DegreeStatisticsLimits& limits, rapidjson::Document::AllocatorType& allocator) {
  rapidjson::Value value(rapidjson::kObjectType);
  value.AddMember("vertex_slots", limits.vertex_slots, allocator);
  value.AddMember("edge_visits", limits.edge_visits, allocator);
  value.AddMember("pair_vertex_visits", limits.pair_vertex_visits, allocator);
  value.AddMember("property_vertex_visits", limits.property_vertex_visits, allocator);
  value.AddMember("property_max_distinct_values", limits.property_max_distinct_values, allocator);
  return value;
}
}  // namespace neug::tools
