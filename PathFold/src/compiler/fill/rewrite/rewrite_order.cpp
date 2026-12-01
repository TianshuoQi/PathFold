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
#include "neug/compiler/binder/rewriter/rewrite_order.h"

#include <string_view>

#include "glog/logging.h"

#include "neug/compiler/binder/binder.h"
#include "neug/compiler/catalog/catalog_entry/fill_index_aux_info.h"
#include "neug/compiler/catalog/catalog_entry/index_catalog_entry.h"
#include "neug/fill/config.h"

namespace neug {
namespace binder {

size_t fillIndexPathLength(const catalog::FillIndexAuxInfo& info) {
  return info.getPatternIR().relsInfo.size();
}

bool admitsIndex(const catalog::IndexCatalogEntry& entry) {
  if (!routeAdmission.active) return true;
  const auto* info =
      dynamic_cast<const catalog::FillIndexAuxInfo*>(&entry.getAuxInfo());
  return info != nullptr && admitsIndexLength(fillIndexPathLength(*info));
}

bool acceptRouteChoice(Binder& binder, std::string_view route,
                       const std::string& choice) {
  if (!binder.hasIndexRewriteReplay()) return true;
  if (routeInvocation.depth > 0) {
    if (routeInvocation.accepted) {
      VLOG(1) << "FILL_ROUTE_CHOICE route=" << route << " accepted=1 (same invocation)";
      return true;
    }
    if (routeInvocation.offered) return false;
    routeInvocation.offered = true;
  }
  const bool accepted = binder.acceptIndexRewriteChoice(choice);
  if (accepted && routeInvocation.depth > 0) routeInvocation.accepted = true;
  VLOG(1) << "FILL_ROUTE_CHOICE route=" << route << " accepted=" << accepted;
  return accepted;
}

}  // namespace binder
}  // namespace neug
