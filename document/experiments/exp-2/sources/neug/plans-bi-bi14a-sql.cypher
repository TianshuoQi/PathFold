/* index_step: bi14a__001 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_fwd INT64 DEFAULT 0;


/* index_step: bi14a__002 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case1_rev INT64 DEFAULT 0;


/* index_step: bi14a__003 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_fwd INT64 DEFAULT 0;


/* index_step: bi14a__004 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case2_rev INT64 DEFAULT 0;


/* index_step: bi14a__005 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_fwd INT64 DEFAULT 0;


/* index_step: bi14a__006 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case3_rev INT64 DEFAULT 0;


/* index_step: bi14a__007 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_fwd INT64 DEFAULT 0;


/* index_step: bi14a__008 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi14_case4_rev INT64 DEFAULT 0;


/* index_step: bi14a__009 */
/* access_mode: update */
/* parallel_index_task: bi14a__009 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case1_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(c) AS cnt);


/* index_step: bi14a__010 */
/* access_mode: update */
/* parallel_index_task: bi14a__010 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case1_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(c) AS cnt);


/* index_step: bi14a__011 */
/* access_mode: update */
/* parallel_index_task: bi14a__011 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case2_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(m) AS cnt);


/* index_step: bi14a__012 */
/* access_mode: update */
/* parallel_index_task: bi14a__012 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case2_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(m) AS cnt);


/* index_step: bi14a__013 */
/* access_mode: update */
/* parallel_index_task: bi14a__013 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case3_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pB)
RETURN pA.id, pB.id, count(m) AS cnt);


/* index_step: bi14a__014 */
/* access_mode: update */
/* parallel_index_task: bi14a__014 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case3_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)-[:LIKES]->(m:COMMENT:POST)-[:HASCREATOR]->(pA)
RETURN pA.id, pB.id, count(m) AS cnt);


/* index_step: bi14a__015 */
/* access_mode: update */
/* parallel_index_task: bi14a__015 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case4_fwd) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pA)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(pB)
RETURN pA.id, pB.id, count(m) AS cnt);


/* index_step: bi14a__016 */
/* access_mode: update */
/* parallel_index_task: bi14a__016 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL KNOWS(bi14_case4_rev) FROM (
MATCH (pA:PERSON)-[knows:KNOWS]->(pB:PERSON)
WITH pA, pB
MATCH (pB)<-[:HASCREATOR]-(m:COMMENT:POST)<-[:LIKES]-(pA)
RETURN pA.id, pB.id, count(m) AS cnt);