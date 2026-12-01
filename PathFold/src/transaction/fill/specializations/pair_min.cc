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
#include "../maintenance_internal.h"

namespace neug {

using catalog::FillEntryType;
using catalog::FillIndexAuxInfo;
using catalog::IndexColumnType;
using common::NodeInfo;
using common::PatternIR;
using common::RelInfo;


bool PatternMaterializedIndex::RefreshStudyPairCountMin(
    PropertyGraph& graph, timestamp_t ts, UpdateTransaction* txn,
    size_t& evaluated_rows) {
  auto& r = *source_runtime_;
  if (!r.studyPairCountMin || !txn || r.studyPairCountMin->pendingPairs.empty())
    return false;
  const auto& proof = *r.studyPairCountMin;
  const auto knows = graph.GetGenericOutgoingGraphView(
      proof.person, proof.person, proof.knows, ts);
  const auto study = graph.GetGenericOutgoingGraphView(
      proof.person, proof.university, proof.study, ts);
  const auto years = graph.GetEdgeDataAccessor(
      proof.person, proof.university, proof.study, proof.yearProperty);
  struct Study { vid_t university; double year; };
  phmap::flat_hash_map<vid_t, std::vector<Study>> byPerson;
  byPerson.reserve(proof.pendingPairs.size());
  auto load = [&](vid_t person) {
    if (byPerson.contains(person)) return true;
    auto& entries = byPerson[person];
    const auto adjacent = study.get_edges(person);
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
      const auto value = years.get_data(edge);
      double year;
      if (value.type() == DataTypeId::kInt32) year = double(value.as_int32());
      else if (value.type() == DataTypeId::kInt64) year = double(value.as_int64());
      else return false;  // COUNT includes this row, while MIN may be NULL.
      entries.push_back({edge.get_vertex(), year});
    }
    return true;
  };
  struct Column {
    int property;
    EdgeDataAccessor accessor;
    std::vector<std::tuple<vid_t, vid_t, int32_t, Property>> updates;
  };
  std::vector<Column> columns;
  for (const auto& name : r.columns)
    columns.push_back({graph.schema().get_edge_schema(proof.person, proof.person,
                           proof.knows)->get_property_index(name),
                       graph.GetEdgeDataAccessor(proof.person, proof.person,
                                                 proof.knows, name), {}});
  const auto countColumn = std::find_if(columns.begin(), columns.end(),
      [&](const auto& column) { return column.property == proof.countProperty; });
  const auto minColumn = std::find_if(columns.begin(), columns.end(),
      [&](const auto& column) { return column.property == proof.minProperty; });
  if (countColumn == columns.end() || minColumn == columns.end()) return false;
  std::vector<vid_t> parallelSources;
  size_t comparisons = 0;
  size_t reusedMin = 0, recomputedMin = 0;
  for (const auto key : proof.pendingPairs) {
    const auto source = vid_t(key >> 32), destination = vid_t(key);
    if (source == destination) return false;  // A TRAIL cannot reuse a physical STUDYAT edge.
    const auto adjacent = knows.get_edges(source);
    size_t multiplicity = 0;
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge)
      multiplicity += edge.get_vertex() == destination;
    if (!multiplicity) continue;
    if (multiplicity > 1) parallelSources.push_back(source);
    if (!load(source) || !load(destination)) return false;
    const auto& left = byPerson.at(source);
    const auto& right = byPerson.at(destination);
    if (!right.empty() && left.size() > (size_t{2000000} - comparisons) / right.size())
      return false;
    comparisons += left.size() * right.size();
    __int128 pairs = 0;
    bool recomputeMin = proof.dirtyMinPairs.contains(key);
    bool hasMin = false;
    double minimum = 0.0;
    if (!recomputeMin) {
      bool found = false;
      for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
        if (edge.get_vertex() != destination) continue;
        found = true;
        const auto count = countColumn->accessor.get_data(edge);
        const auto min = minColumn->accessor.get_data(edge);
        if (count.type() != DataTypeId::kInt64 ||
            min.type() != DataTypeId::kDouble ||
            !std::isfinite(min.as_double())) {
          recomputeMin = true;
        } else {
          hasMin = count.as_int64() > 0;
          minimum = min.as_double();
        }
        break;
      }
      if (!found) recomputeMin = true;
    }
    if (recomputeMin) { hasMin = false; minimum = 0.0; ++recomputedMin; }
    else ++reusedMin;
    for (const auto& a : left)
      for (const auto& b : right)
        if (a.university == b.university) {
          ++pairs;
          if (recomputeMin) {
            const double gap = a.year >= b.year ? a.year - b.year : b.year - a.year;
            if (!hasMin || gap < minimum) { minimum = gap; hasMin = true; }
          }
        }
    pairs *= multiplicity;
    if (pairs > std::numeric_limits<int64_t>::max()) return false;
    if (!recomputeMin && pairs != 0) {
      const auto candidate = proof.insertedMinCandidates.find(key);
      if (candidate != proof.insertedMinCandidates.end() &&
          (!hasMin || candidate->second < minimum)) {
        minimum = candidate->second;
        hasMin = true;
      }
    }
    if (pairs == 0) hasMin = false;
    const auto count = Property::from_int64(int64_t(pairs));
    const auto min = Property::from_double(hasMin ? minimum : 0.0);
    const auto present = Property::from_int64(pairs != 0);
    for (auto edge = adjacent.begin(); edge != adjacent.end(); ++edge) {
      if (edge.get_vertex() != destination) continue;
      for (auto& column : columns) {
        const auto value = column.property == proof.countProperty ? count :
                           column.property == proof.minProperty ? min : present;
        if (column.accessor.get_data(edge) != value)
          column.updates.emplace_back(source, destination, edge.get_offset(), value);
      }
    }
    ++evaluated_rows;
  }
  for (const auto& column : columns)
    if (!column.updates.empty() &&
        !txn->UpdateEdgePropertyBatch(proof.person, proof.person, proof.knows,
                                      column.property, column.updates,
                                      max_maintenance_workers_))
      THROW_RUNTIME_ERROR("Study pair writeback failed");
  for (auto source : parallelSources) r.unsafeKeys.insert({proof.person, source});
  if (FillMaintenanceProfileEnabled())
    LOG(INFO) << "StudyPairMinProfile target=" << target_name_
              << " reused=" << reusedMin
              << " recomputed=" << recomputedMin;
  return true;
}

}  // namespace neug
