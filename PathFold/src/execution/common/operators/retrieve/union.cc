/** Copyright 2020 Alibaba Group Holding Limited.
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

#include "neug/execution/common/operators/retrieve/union.h"

#include <glog/logging.h>
#include "neug/execution/common/context.h"
#include "neug/utils/result.h"

namespace neug {

namespace execution {

neug::result<Context> Union::union_op(std::vector<Context>&& ctxs) {
  if (ctxs.empty()) {
    LOG(ERROR) << "Union: no input context";
    RETURN_INVALID_ARGUMENT_ERROR("Union: no input context");
  }
  Context merged = std::move(ctxs[0]);
  for (size_t i = 1; i < ctxs.size(); ++i) {
    if (merged.columns.size() != ctxs[i].columns.size()) {
      LOG(ERROR) << "Union: column size not match";
      RETURN_INVALID_ARGUMENT_ERROR("Union: column size not match");
    }
    merged = merged.union_ctx(ctxs[i]);
  }
  return merged;
}

}  // namespace execution

}  // namespace neug
