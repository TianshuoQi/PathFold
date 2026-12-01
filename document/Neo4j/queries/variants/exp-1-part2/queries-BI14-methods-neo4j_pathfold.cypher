CYPHER runtime=slotted

MATCH
  (country1:Country {name: $country1})<-[:IS_PART_OF]-(city1:City)<-[:IS_LOCATED_IN]-(person1:Person),
  (country2:Country {name: $country2})<-[:IS_PART_OF]-(city2:City)<-[:IS_LOCATED_IN]-(person2:Person),
  (person1)-[knows:KNOWS]-(person2)
WITH person1, person2, city1,
     CASE WHEN person1.id < person2.id
       THEN coalesce(knows.bi14_case1_fwd, 0)
       ELSE coalesce(knows.bi14_case1_rev, 0)
     END AS case1Count,
     CASE WHEN person1.id < person2.id
       THEN coalesce(knows.bi14_case2_fwd, 0)
       ELSE coalesce(knows.bi14_case2_rev, 0)
     END AS case2Count,
     CASE WHEN person1.id < person2.id
       THEN coalesce(knows.bi14_case3_fwd, 0)
       ELSE coalesce(knows.bi14_case3_rev, 0)
     END AS case3Count,
     CASE WHEN person1.id < person2.id
       THEN coalesce(knows.bi14_case4_fwd, 0)
       ELSE coalesce(knows.bi14_case4_rev, 0)
     END AS case4Count
WITH person1, person2, city1,
     CASE WHEN case1Count = 0 THEN 0 ELSE 4 END
     + CASE WHEN case2Count = 0 THEN 0 ELSE 1 END
     + CASE WHEN case3Count = 0 THEN 0 ELSE 10 END
     + CASE WHEN case4Count = 0 THEN 0 ELSE 1 END AS score
ORDER BY
  city1.name ASC,
  score DESC,
  person1.id ASC,
  person2.id ASC
WITH city1, collect({score: score, person1Id: person1.id, person2Id: person2.id})[0] AS top
RETURN
  top.person1Id,
  top.person2Id,
  city1.name,
  top.score
ORDER BY
  top.score DESC,
  top.person1Id ASC,
  top.person2Id ASC
LIMIT 100
