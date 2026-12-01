/**
 * Copyright 2020 Alibaba Group Holding Limited.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * 	http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#include "neug/execution/common/operators/retrieve/path_expand.h"
#include "neug/execution/common/operators/retrieve/weighted_shortest_path_procedure.h"

namespace neug {
namespace execution {

neug::result<Context> parallel_weighted_shortest_path_procedure(
    const StorageReadInterface& graph, Context&& ctx,
    const function::WeightedShortestPathFuncInput& input) {
  return PathExpand::parallel_any_weighted_shortest_path(
      graph, std::move(ctx), input.pathParams, input.weightFunc,
      input.predicate, input.threadCount);
}

}  // namespace execution
}  // namespace neug
