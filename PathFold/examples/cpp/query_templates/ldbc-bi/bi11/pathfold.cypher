MATCH (a:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country1:PLACE {name : '{}'}), (a)-[k1:KNOWS]-(b:PERSON)
WHERE a.id < b.id AND $startDate <= k1.creationDate AND k1.creationDate <= $endDate
WITH DISTINCT a, b
MATCH (b)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country2:PLACE {name : '{}'})
WITH DISTINCT a, b
MATCH (b)-[k2:KNOWS]-(c:PERSON), (c)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country3:PLACE {name : '{}'})
WHERE b.id < c.id AND $startDate <= k2.creationDate AND k2.creationDate <= $endDate
WITH DISTINCT a, b, c
MATCH (c)-[k3:KNOWS]-(a)
WHERE $startDate <= k3.creationDate AND k3.creationDate <= $endDate
WITH DISTINCT a, b, c
RETURN count(*) AS count;
