MATCH
  (country1:Country {name: $country1})<-[:IS_PART_OF]-(city1:City)<-[:IS_LOCATED_IN]-(person1:Person),
  (country2:Country {name: $country2})<-[:IS_PART_OF]-(city2:City)<-[:IS_LOCATED_IN]-(person2:Person),
  (person1)-[knows:KNOWS]-(person2)
WITH collect(DISTINCT toString(id(person1)) + ':' + toString(id(person2))) AS keys
WITH apoc.map.fromPairs([k IN keys | [k, true]]) AS wanted
CALL (wanted) {
  UNWIND $VA AS r WITH r, toString(r[0]) + ':' + toString(r[1]) AS k WHERE wanted[k] = true
  RETURN apoc.map.fromPairs(collect([k, r[2]])) AS c1
}
CALL (wanted) {
  UNWIND $VB AS r WITH r, toString(r[0]) + ':' + toString(r[1]) AS k WHERE wanted[k] = true
  RETURN apoc.map.fromPairs(collect([k, r[2]])) AS c2
}
CALL (wanted) {
  UNWIND $VC AS r WITH r, toString(r[0]) + ':' + toString(r[1]) AS k WHERE wanted[k] = true
  RETURN apoc.map.fromPairs(collect([k, r[2]])) AS c3
}
CALL (wanted) {
  UNWIND $VD AS r WITH r, toString(r[0]) + ':' + toString(r[1]) AS k WHERE wanted[k] = true
  RETURN apoc.map.fromPairs(collect([k, r[2]])) AS c4
}
MATCH
  (country1:Country {name: $country1})<-[:IS_PART_OF]-(city1:City)<-[:IS_LOCATED_IN]-(person1:Person),
  (country2:Country {name: $country2})<-[:IS_PART_OF]-(city2:City)<-[:IS_LOCATED_IN]-(person2:Person),
  (person1)-[knows:KNOWS]-(person2)
WITH person1, person2, city1, toString(id(person1)) + ':' + toString(id(person2)) AS k, c1, c2, c3, c4
WITH person1, person2, city1,
     coalesce(c1[k], 0) AS case1Count,
     coalesce(c2[k], 0) AS case2Count,
     coalesce(c3[k], 0) AS case3Count,
     coalesce(c4[k], 0) AS case4Count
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
