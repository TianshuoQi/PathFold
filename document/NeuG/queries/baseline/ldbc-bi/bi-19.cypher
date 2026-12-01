MATCH (person2:PERSON)-[:ISLOCATEDIN]->(city2:PLACE {id: {}})
MATCH (person2)-[e:KNOWS* WSHORTEST(CASE
    pattern_agg('count', '($s)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($t)')
  + pattern_agg('count', '($t)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($s)')
  WHEN 0 THEN 10000000000000.0
  ELSE CASE
    WHEN ROUND(40.0 - SQRT(
        pattern_agg('count', '($s)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($t)')
      + pattern_agg('count', '($t)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($s)')
    ), 0) > 1.0
    THEN ROUND(40.0 - SQRT(
        pattern_agg('count', '($s)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($t)')
      + pattern_agg('count', '($t)<-[:HASCREATOR]-(:COMMENT)-[:REPLYOF]->(:COMMENT:POST)-[:HASCREATOR]->($s)')
    ), 0)
    ELSE 1.0
  END
END)]-(person1:PERSON)-[:ISLOCATEDIN]->(city1:PLACE {id: {}})
WITH person1.id AS person1Id, person2.id AS person2Id,
     cast(cost(e), 'DOUBLE') AS totalWeight
WITH min(totalWeight) AS minWeight,
     collect([cast(person1Id, 'DOUBLE'), cast(person2Id, 'DOUBLE'), totalWeight]) AS results
UNWIND results AS result
WITH cast(result[0], 'INT64') AS person1Id,
     cast(result[1], 'INT64') AS person2Id,
     result[2] AS totalWeight,
     minWeight
WHERE totalWeight = minWeight AND minWeight < 10000000000000.0
RETURN person1Id, person2Id, totalWeight
ORDER BY person1Id, person2Id;
