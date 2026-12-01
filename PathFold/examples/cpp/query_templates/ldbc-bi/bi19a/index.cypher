ALTER TABLE KNOWS DROP IF EXISTS weight_bi19;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS weight_bi19 DOUBLE DEFAULT 10000000000000.0;

FILL /* parallel_index_task: bi19_reply_fwd
        parallel_index_threads: 32
      */ KNOWS(bi14_case1_fwd, bi15_post_fwd) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pB)
  RETURN pA.id, pB.id, count(comment),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));

FILL /* parallel_index_task: bi19_reply_rev
        parallel_index_threads: 32
      */ KNOWS(bi14_case1_rev, bi15_post_rev) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pB)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pA)
  RETURN pA.id, pB.id, count(comment),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END));

FILL /* parallel_index_task: bi19_weight
        depends_on: bi19_reply_fwd, bi19_reply_rev
        parallel_index_threads: 64
      */ KNOWS(weight_bi19) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB, knows,
       knows.bi14_case1_fwd + knows.bi14_case1_rev AS replyCount
  WHERE replyCount > 0
  WITH pA, pB, ROUND(40.0 - SQRT(replyCount), 0) AS score
  RETURN pA.id, pB.id, CASE WHEN score > 1.0 THEN score ELSE 1.0 END);
