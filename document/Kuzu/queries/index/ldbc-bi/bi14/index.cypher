// Store the four BI14 interaction-case counts in both directions of each
// KNOWS relationship. Fwd means lower Person.id to higher Person.id. Country
// filters, score weights, ranking, and final ordering remain query work.
DROP TABLE IF EXISTS BI14_SCORE;

ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_fwd;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case1_rev;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_fwd;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case2_rev;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_fwd;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case3_rev;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_fwd;
ALTER TABLE KNOWS DROP IF EXISTS bi14_case4_rev;
ALTER TABLE KNOWS ADD bi14_case1_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case1_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case2_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case2_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case3_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case3_rev INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case4_fwd INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD bi14_case4_rev INT64 DEFAULT 0;

MATCH (from:PERSON)<-[:HASCREATOR]-(reply:COMMENT)-[:REPLYOF]->
      (:POST:COMMENT)-[:HASCREATOR]->(to:PERSON)
WITH from, to, count(reply) AS interactionCount
MATCH (from)-[knows:KNOWS]->(to)
SET knows.bi14_case1_fwd = interactionCount,
    knows.bi14_case2_rev = interactionCount;

MATCH (from:PERSON)<-[:HASCREATOR]-(reply:COMMENT)-[:REPLYOF]->
      (:POST:COMMENT)-[:HASCREATOR]->(to:PERSON)
WITH from, to, count(reply) AS interactionCount
MATCH (to)-[knows:KNOWS]->(from)
SET knows.bi14_case1_rev = interactionCount,
    knows.bi14_case2_fwd = interactionCount;

MATCH (from:PERSON)-[:LIKES]->(message:POST:COMMENT)-[:HASCREATOR]->(to:PERSON)
WITH from, to, count(message) AS interactionCount
MATCH (from)-[knows:KNOWS]->(to)
SET knows.bi14_case3_fwd = interactionCount,
    knows.bi14_case4_rev = interactionCount;

MATCH (from:PERSON)-[:LIKES]->(message:POST:COMMENT)-[:HASCREATOR]->(to:PERSON)
WITH from, to, count(message) AS interactionCount
MATCH (to)-[knows:KNOWS]->(from)
SET knows.bi14_case3_rev = interactionCount,
    knows.bi14_case4_fwd = interactionCount;
