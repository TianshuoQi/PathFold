ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi15_post_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_rev INT64 DEFAULT 0;
FILL /* parallel_index_task: bi14_case1_fwd
        parallel_index_threads: 64
      */ KNOWS(bi14_case1_fwd, bi15_post_fwd, bi14_case2_rev) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pB)
  RETURN pA.id, pB.id, count(c),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END),
         sum(1)
);
FILL /* parallel_index_task: bi14_case1_rev
        parallel_index_threads: 64
      */ KNOWS(bi14_case1_rev, bi15_post_rev, bi14_case2_fwd) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pB)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(target:COMMENT:POST)-[:HASCREATOR]->(pA)
  RETURN pA.id, pB.id, count(c),
         sum(CASE label(target) = 'POST' WHEN TRUE THEN 1 ELSE 0 END),
         sum(1)
);
FILL /* parallel_index_task: bi14_case3_fwd
        parallel_index_threads: 64
      */ KNOWS(bi14_case3_fwd, bi14_case4_rev) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pB)
  RETURN pA.id, pB.id, count(m), sum(1)
);
FILL /* parallel_index_task: bi14_case3_rev
        parallel_index_threads: 64
      */ KNOWS(bi14_case3_rev, bi14_case4_fwd) FROM (
  MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pB)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pA)
  RETURN pA.id, pB.id, count(m), sum(1)
);
