MATCH (personA:PERSON)-[knows:KNOWS]->(personB:PERSON)
OPTIONAL MATCH
  (personA)-[saA:STUDYAT]->(university:ORGANISATION)<-[saB:STUDYAT]-(personB)
WITH
  knows,
  CASE
  WHEN saA.classYear >= saB.classYear THEN saA.classYear - saB.classYear
  ELSE saB.classYear - saA.classYear
  END AS classYearDistance
WITH
  knows,
  min(classYearDistance) AS minClassYearDistance
SET knows.bi20_weight =
  CASE
  WHEN minClassYearDistance IS NULL THEN 10000000000000.0
  ELSE cast(minClassYearDistance + 1, 'DOUBLE')
  END;
