// Shared online interaction aggregates for BI15 and BI19.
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
// Per-pair sufficient statistics for automatic online BI20 rewriting.
ALTER TABLE KNOWS ADD IF NOT EXISTS bi20StudyPairCount INT64 DEFAULT 0;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi20MinYearGap DOUBLE DEFAULT 0.0;
FILL KNOWS(bi20StudyPairCount, bi20MinYearGap) FROM (
  MATCH (personA:PERSON)-[:KNOWS]->(personB:PERSON)
  WITH personA, personB
  MATCH (personA)-[a:STUDYAT]->(university:ORGANISATION)<-[b:STUDYAT]-(personB)
  RETURN personA.id, personB.id, count(a),
         min(CASE WHEN cast(a.classYear, 'DOUBLE') >= cast(b.classYear, 'DOUBLE')
             THEN cast(a.classYear, 'DOUBLE') - cast(b.classYear, 'DOUBLE')
             ELSE cast(b.classYear, 'DOUBLE') - cast(a.classYear, 'DOUBLE') END));
