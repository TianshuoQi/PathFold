ALTER TABLE KNOWS DROP IF EXISTS bi20_weight;
ALTER TABLE KNOWS ADD IF NOT EXISTS bi20_weight DOUBLE DEFAULT 10000000000000.0;
FILL KNOWS(bi20_weight) FROM (
  MATCH
    (personA:PERSON)-[knows:KNOWS]->(personB:PERSON),
    (personA)-[saA:STUDYAT]->(university:ORGANISATION)<-[saB:STUDYAT]-(personB)
  RETURN personA.id, personB.id,
    cast(min(CASE
             WHEN saA.classYear >= saB.classYear THEN saA.classYear - saB.classYear
             ELSE saB.classYear - saA.classYear
             END) + 1, 'DOUBLE')
);
