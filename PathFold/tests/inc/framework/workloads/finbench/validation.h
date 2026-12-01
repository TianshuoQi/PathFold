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

#include "framework/test_common.h"

namespace inc_test::finbench {
// Independent base-CSR oracle for the first optimization group: TCR6/7/9.
bool validateAggregates(neug::NeugDB& db, const IndexSpec& spec,
                        const std::string& stage);
bool validateComplexAggregates(neug::NeugDB& db, const IndexSpec& spec,
                               const std::string& stage);
// NODE snapshot keys/counts stay exact; DOUBLE sums allow only roundoff.
bool compareAggregateSnapshots(const std::vector<std::string>& left,
                               const std::vector<std::string>& right,
                               const std::string& stage);
}
