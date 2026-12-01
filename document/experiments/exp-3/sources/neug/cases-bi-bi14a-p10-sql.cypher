MATCH
(country1:PLACE {name: 'Indonesia'})<-[:ISPARTOF]-(city1:PLACE)<-[:ISLOCATEDIN]-(person1:PERSON),
(country2:PLACE {name: 'Philippines'})<-[:ISPARTOF]-(city2:PLACE)<-[:ISLOCATEDIN]-(person2:PERSON),
(person1)-[knows:KNOWS]-(person2)
OPTIONAL MATCH (person1)<-[:HASCREATOR]-(c1:COMMENT)-[:REPLYOF]->(:POST:COMMENT)-[:HASCREATOR]->(person2)
OPTIONAL MATCH (person1)<-[:HASCREATOR]-(m2:COMMENT:POST)<-[:REPLYOF]-(:COMMENT)-[:HASCREATOR]->(person2)
OPTIONAL MATCH (person1)-[:LIKES]->(m3:POST:COMMENT)-[:HASCREATOR]->(person2)
OPTIONAL MATCH (person1)<-[:HASCREATOR]-(m4:POST:COMMENT)<-[:LIKES]-(person2)
WITH person1.id AS person1Id,
     person2.id AS person2Id,
     city1.name AS cityName,
     CASE WHEN count(c1) = 0 THEN 0 ELSE 4 END +
     CASE WHEN count(m2) = 0 THEN 0 ELSE 1 END +
     CASE WHEN count(m3) = 0 THEN 0 ELSE 10 END +
     CASE WHEN count(m4) = 0 THEN 0 ELSE 1 END AS score
ORDER BY cityName ASC, score DESC, person1Id ASC, person2Id ASC
WITH cityName, COLLECT(person1Id)[0] AS person1Id,
     COLLECT(person2Id)[0] AS person2Id, COLLECT(score)[0] AS score
RETURN person1Id, person2Id, cityName, score
ORDER BY score DESC, person1Id ASC, person2Id ASC
LIMIT 100