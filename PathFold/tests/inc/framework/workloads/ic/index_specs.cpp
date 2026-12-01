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

EdgeGroup icReplyOf() {
  return group("REPLYOF", {edge("COMMENT", "REPLYOF", "COMMENT"),
                           edge("COMMENT", "REPLYOF", "POST")});
}

EdgeGroup icKnows() {
  return group("KNOWS", {edge("PERSON", "KNOWS", "PERSON", {"creationDate"},
                              {{"ic14_weight_v2", "0"}})});
}

EdgeGroup hasCreator() {
  return group("HASCREATOR",
               {edge("COMMENT", "HASCREATOR", "PERSON", {"creationDate"}),
                edge("POST", "HASCREATOR", "PERSON", {"creationDate"})});
}

EdgeGroup icContainerOf() {
  return group("CONTAINEROF", {edge("FORUM", "CONTAINEROF", "POST")});
}

EdgeGroup icHasMember() {
  return group("HASMEMBER", {edge("FORUM", "HASMEMBER", "PERSON", {"joinDate"},
                                  {{"postCount", "0"}})});
}

}  // namespace

std::vector<IndexSpec> icIndexSpecs() {
  std::vector<IndexSpec> specs = {
      {"ic_ic5",
       {"MATCH (f:FORUM)-[e:HASMEMBER]->(p:PERSON) "
        "RETURN f.id, p.id, e.postCount"},
       {withFillTargets(hasCreator(), {"HASMEMBER(postCount)"}),
        withFillTargets(icContainerOf(), {"HASMEMBER(postCount)"}),
        withFillTargets(icHasMember(), {"HASMEMBER(postCount)"})},
       {"ALTER TABLE HASMEMBER DROP IF EXISTS postCount"}},
      {"ic_ic14",
       {"MATCH (a:PERSON)-[e:KNOWS]->(b:PERSON) "
        "RETURN a.id, b.id, e.ic14_weight_v2"},
       {withFillTargets(icKnows(), {"KNOWS(ic14_weight_v2)"}),
        withFillTargets(hasCreator(), {"KNOWS(ic14_weight_v2)"}),
        withFillTargets(icReplyOf(), {"KNOWS(ic14_weight_v2)"})},
       {"ALTER TABLE KNOWS DROP IF EXISTS ic14_weight_v2"}},
  };
  return specs;
}

}  // namespace inc_test
