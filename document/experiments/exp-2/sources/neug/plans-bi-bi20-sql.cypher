/* index_step: bi20__001 */
/* access_mode: schema */
ALTER TABLE KNOWS DROP IF EXISTS bi20_weight;


/* index_step: bi20__002 */
/* access_mode: schema */
ALTER TABLE KNOWS ADD IF NOT EXISTS bi20_weight DOUBLE DEFAULT 10000000000000.0;


/* index_step: bi20__003 */
/* access_mode: update */
FILL KNOWS(bi20_weight) FROM (
  MATCH
    (personA:PERSON)-[knows:KNOWS]->(personB:PERSON),
    (personA)-[saA:STUDYAT]->(university:ORGANISATION)<-[saB:STUDYAT]-(personB)
  WITH
    personA,
    personB,
    CASE
    WHEN saA.classYear >= saB.classYear THEN saA.classYear - saB.classYear
    ELSE saB.classYear - saA.classYear
    END AS classYearDistance
  WITH personA, personB, min(classYearDistance) + 1 AS weight
  RETURN personA.id, personB.id, cast(weight, 'DOUBLE')
);