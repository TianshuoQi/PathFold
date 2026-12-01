ALTER TABLE KNOWS DROP IF EXISTS bi15_weight;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_weight DOUBLE DEFAULT 1.0;

FILL /* parallel_index_task: bi15_reply_fwd
        parallel_index_threads: 32
      */ KNOWS(bi14_case1_fwd, bi15_post_fwd) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pB)
  RETURN pA.id, pB.id, count(comment),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));

FILL /* parallel_index_task: bi15_reply_rev
        parallel_index_threads: 32
      */ KNOWS(bi14_case1_rev, bi15_post_rev) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pB)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pA)
  RETURN pA.id, pB.id, count(comment),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));

FILL /* parallel_index_task: bi15_weight
        depends_on: bi15_reply_fwd, bi15_reply_rev
        parallel_index_threads: 64
      */ KNOWS(bi15_weight) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB, knows,
       knows.bi14_case1_fwd + knows.bi14_case1_rev AS replyCount,
       knows.bi15_post_fwd + knows.bi15_post_rev AS postReplyCount
  WHERE replyCount > 0
  RETURN pA.id, pB.id,
         1.0 / (0.5 * (replyCount + postReplyCount) + 1.0));
