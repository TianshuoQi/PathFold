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

EdgeGroup relation(const std::string& source, const std::string& label,
                   const std::string& destination,
                   std::vector<std::string> targets) {
  return withFillTargets(group(label, {edge(source, label, destination)}),
                         std::move(targets));
}
}  // namespace

std::vector<IndexSpec> lsqbIndexSpecs() {
  return {
      {"lsqb_q1",
       {"MATCH (f:Forum) RETURN f.ForumId, f.lsqb_q1_path_count"},
       {relation("Forum", "Forum_containerOf_Post", "Post",
                 {"Forum(lsqb_q1_path_count)"}),
        relation("Comment", "Comment_replyOf_Post", "Post",
                 {"Forum(lsqb_q1_path_count)"}),
        relation("Comment", "Comment_hasTag_Tag", "Tag",
                 {"Forum(lsqb_q1_path_count)"}),
        relation("Tag", "Tag_hasType_TagClass", "TagClass",
                 {"Forum(lsqb_q1_path_count)"})},
       dropProperties({{"Forum", "lsqb_q1_path_count"}})},
      {"lsqb_q2",
       {"MATCH (a:Person)-[e:Person_knows_Person]->(b:Person) "
        "RETURN a.PersonId, b.PersonId, e.q2_cnt_fwd, e.q2_cnt_rev"},
       {relation("Comment", "Comment_hasCreator_Person", "Person",
                 {"Person_knows_Person(q2_cnt_fwd)",
                  "Person_knows_Person(q2_cnt_rev)"}),
        relation("Comment", "Comment_replyOf_Post", "Post",
                 {"Person_knows_Person(q2_cnt_fwd)",
                  "Person_knows_Person(q2_cnt_rev)"}),
        relation("Post", "Post_hasCreator_Person", "Person",
                 {"Person_knows_Person(q2_cnt_fwd)",
                  "Person_knows_Person(q2_cnt_rev)"}),
        withFillTargets(
            group("Person_knows_Person",
                  {edge("Person", "Person_knows_Person", "Person", {},
                        {{"q2_cnt_fwd", "0"}, {"q2_cnt_rev", "0"}})}),
            {"Person_knows_Person(q2_cnt_fwd)",
             "Person_knows_Person(q2_cnt_rev)"})},
       dropProperties({{"Person_knows_Person", "q2_cnt_fwd"},
                       {"Person_knows_Person", "q2_cnt_rev"}})},
      {"lsqb_q4",
       {"MATCH (p:Post) RETURN p.PostId, p.q4_msg_cnt",
        "MATCH (c:Comment) RETURN c.CommentId, c.q4_msg_cnt"},
       {relation("Person", "Person_likes_Post", "Post", {"Post(q4_msg_cnt)"}),
        relation("Comment", "Comment_replyOf_Post", "Post",
                 {"Post(q4_msg_cnt)"}),
        relation("Person", "Person_likes_Comment", "Comment",
                 {"Comment(q4_msg_cnt)"}),
        relation("Comment", "Comment_replyOf_Comment", "Comment",
                 {"Comment(q4_msg_cnt)"})},
       dropProperties({{"Post", "q4_msg_cnt"}, {"Comment", "q4_msg_cnt"}})},
      {"lsqb_q5",
       {"MATCH (p:Post)-[e:q5_index]->(t:Tag) RETURN p.PostId, t.TagId, "
        "e.q5_count",
        "MATCH (c:Comment)-[e:q5_index]->(t:Tag) RETURN c.CommentId, t.TagId, "
        "e.q5_count"},
       {relation("Comment", "Comment_replyOf_Post", "Post",
                 {"q5_index_Post_Tag()"}),
        relation("Comment", "Comment_replyOf_Comment", "Comment",
                 {"q5_index_Comment_Tag()"}),
        relation("Comment", "Comment_hasTag_Tag", "Tag",
                 {"q5_index_Post_Tag()", "q5_index_Comment_Tag()"})},
       dropTables({"q5_index"})},
      // index/lsqb/q6/index.cypher (7f3b5cd1): neighbor interest count over
      // Person_knows_Person (both directions) and Person_hasInterest_Tag.
      {"lsqb_q6",
       {"MATCH (p:Person) RETURN p.PersonId, p.lsqb_q6_neighbor_interest_count"},
       {relation("Person", "Person_knows_Person", "Person",
                 {"Person(lsqb_q6_neighbor_interest_count)"}),
        relation("Person", "Person_hasInterest_Tag", "Tag",
                 {"Person(lsqb_q6_neighbor_interest_count)"})},
       dropProperties({{"Person", "lsqb_q6_neighbor_interest_count"}})},
      {"lsqb_q7",
       {"MATCH (p:Post) RETURN p.PostId, p.q7_like_cnt, p.q7_reply_count",
        "MATCH (c:Comment) RETURN c.CommentId, c.q7_like_cnt, "
        "c.q7_reply_count"},
       {relation("Person", "Person_likes_Post", "Post", {"Post(q7_like_cnt)"}),
        relation("Comment", "Comment_replyOf_Post", "Post",
                 {"Post(q7_reply_count)"}),
        relation("Person", "Person_likes_Comment", "Comment",
                 {"Comment(q7_like_cnt)"}),
        relation("Comment", "Comment_replyOf_Comment", "Comment",
                 {"Comment(q7_reply_count)"})},
       dropProperties({{"Post", "q7_like_cnt"},
                       {"Post", "q7_reply_count"},
                       {"Comment", "q7_like_cnt"},
                       {"Comment", "q7_reply_count"}})},
      {"lsqb_q8",
       {"MATCH (a:Tag)-[e:q8_tag_pair_index]->(b:Tag) RETURN a.TagId, b.TagId, "
        "e.pathCount"},
       {relation("Post", "Post_hasTag_Tag", "Tag", {"q8_tag_pair_index()"}),
        relation("Comment", "Comment_hasTag_Tag", "Tag",
                 {"q8_tag_pair_index()"}),
        relation("Comment", "Comment_replyOf_Post", "Post",
                 {"q8_tag_pair_index()"}),
        relation("Comment", "Comment_replyOf_Comment", "Comment",
                 {"q8_tag_pair_index()"})},
       dropTables({"q8_tag_pair_index"})},
  };
}

}  // namespace inc_test
