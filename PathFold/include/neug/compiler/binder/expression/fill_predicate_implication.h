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

#include <memory>
#include <vector>

#include "neug/generated/proto/plan/expr.pb.h"
#include "neug/utils/api.h"

namespace neug::binder {

// Proves TRUE(premises) => TRUE(conclusion) for conjunctions of signed integer
// comparisons. Unknown syntax/types, arithmetic and parameters return false;
// false is not a counterexample and must never authorize a rewrite.
NEUG_API bool provesFillIntegerPredicate(
    const std::vector<std::shared_ptr<::common::Expression>>& premises,
    const ::common::Expression& conclusion);

}  // namespace neug::binder
