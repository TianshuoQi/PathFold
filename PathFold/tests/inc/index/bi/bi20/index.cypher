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
             ELSE cast(b.classYear, 'DOUBLE') - cast(a.classYear, 'DOUBLE') END)
);
