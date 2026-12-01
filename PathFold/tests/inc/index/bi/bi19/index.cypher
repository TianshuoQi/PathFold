// Online interaction aggregates for BI19.
// Separate target columns avoid ownership conflicts with existing BI14 FILLs.
ALTER TABLE KNOWS ADD IF NOT EXISTS biWeightedReplyForward INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS biWeightedPostReplyForward INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS biWeightedReplyReverse INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS biWeightedPostReplyReverse INT64 DEFAULT 0;
FILL KNOWS(biWeightedReplyForward, biWeightedPostReplyForward) FROM (
  MATCH (a:PERSON)-[:KNOWS]->(b:PERSON)
  WITH a,b
  MATCH (a)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(m:COMMENT:POST)-[:HASCREATOR]->(b)
  RETURN a.id,b.id,count(c),sum(CASE label(m)='POST' WHEN TRUE THEN 1 ELSE 0 END));
FILL KNOWS(biWeightedReplyReverse, biWeightedPostReplyReverse) FROM (
  MATCH (a:PERSON)-[:KNOWS]->(b:PERSON)
  WITH a,b
  MATCH (b)<-[:HASCREATOR]-(c:COMMENT)-[:REPLYOF]->(m:COMMENT:POST)-[:HASCREATOR]->(a)
  RETURN a.id,b.id,count(c),sum(CASE label(m)='POST' WHEN TRUE THEN 1 ELSE 0 END));
