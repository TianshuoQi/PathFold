MATCH (:FORUM)-[summary:BI4_MESSAGE_COUNT]->(:PERSON) DELETE summary;
MATCH (message:COMMENT) SET message.likeCount = 0, message.replyCount = 0;
MATCH (message:POST) SET message.likeCount = 0, message.replyCount = 0;
MATCH (person:PERSON) SET person.likeCount = 0;
MATCH (:PERSON)-[knows:KNOWS]->(:PERSON) SET knows.bi14_case1_fwd = 0, knows.bi14_case1_rev = 0, knows.bi15_post_fwd = 0, knows.bi15_post_rev = 0, knows.bi14_case2_fwd = 0, knows.bi14_case2_rev = 0, knows.bi14_case3_fwd = 0, knows.bi14_case3_rev = 0, knows.bi14_case4_fwd = 0, knows.bi14_case4_rev = 0;
MATCH (:PERSON)-[knows:KNOWS]->(:PERSON) SET knows.weight_bi19 = 10000000000000.0;
MATCH (:PERSON)-[knows:KNOWS]->(:PERSON) SET knows.bi20_weight = 10000000000000.0;
