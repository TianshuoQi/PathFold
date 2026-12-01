MATCH
(country1:PLACE {name: '{}'})<-[:ISPARTOF]-(city1:PLACE)<-[:ISLOCATEDIN]-(person1:PERSON),
(country2:PLACE {name: '{}'})<-[:ISPARTOF]-(city2:PLACE)<-[:ISLOCATEDIN]-(person2:PERSON),
(person1)-[knows:KNOWS]-(person2)
WITH
  person1,
  person2,
  city1,
  CASE WHEN START_NODE(knows) = person1 THEN knows.bi14_case1_fwd ELSE knows.bi14_case1_rev END AS c1,
  CASE WHEN START_NODE(knows) = person1 THEN knows.bi14_case2_fwd ELSE knows.bi14_case2_rev END AS c2,
  CASE WHEN START_NODE(knows) = person1 THEN knows.bi14_case3_fwd ELSE knows.bi14_case3_rev END AS c3,
  CASE WHEN START_NODE(knows) = person1 THEN knows.bi14_case4_fwd ELSE knows.bi14_case4_rev END AS c4
WITH
  person1,
  person2,
  city1,
  CASE WHEN c1 = 0 THEN 0 ELSE 4 END +
  CASE WHEN c2 = 0 THEN 0 ELSE 1 END +
  CASE WHEN c3 = 0 THEN 0 ELSE 10 END +
  CASE WHEN c4 = 0 THEN 0 ELSE 1 END AS score
ORDER BY city1.name ASC, score DESC, person1.id ASC, person2.id ASC
WITH city1, COLLECT(person1.id)[0] AS person1Id, COLLECT(person2.id)[0] AS person2Id, COLLECT(score)[0] AS score
RETURN person1Id, person2Id, city1.name AS cityName, score
ORDER BY score DESC, person1Id ASC, person2Id ASC
LIMIT 100
