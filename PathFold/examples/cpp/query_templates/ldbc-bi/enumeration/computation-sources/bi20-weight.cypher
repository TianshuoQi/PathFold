MATCH (personA:PERSON)-[:KNOWS]->(personB:PERSON)
OPTIONAL MATCH
  (personA)-[saA:STUDYAT]->(university:ORGANISATION)<-[saB:STUDYAT]-(personB)
WITH personA, personB,
  CASE WHEN saA.classYear >= saB.classYear THEN saA.classYear - saB.classYear
  ELSE saB.classYear - saA.classYear END AS classYearDistance
WITH personA, personB, min(classYearDistance) AS minClassYearDistance
RETURN personA, personB,
  CASE WHEN minClassYearDistance IS NULL THEN 10000000000000.0
  ELSE cast(minClassYearDistance + 1, 'DOUBLE') END AS bi20_weight;
