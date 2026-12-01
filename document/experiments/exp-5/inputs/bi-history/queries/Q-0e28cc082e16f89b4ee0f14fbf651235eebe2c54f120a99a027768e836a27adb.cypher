MATCH (a:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country1:PLACE {name : CAST("China", "STRING")}), (a)-[k1:KNOWS]-(b:PERSON)
WHERE a.id < b.id
  AND CAST("2012-10-19T00:00:00", "TIMESTAMP") <= k1.creationDate
  AND k1.creationDate <= CAST("2013-01-19T00:00:00", "TIMESTAMP")
WITH DISTINCT a, b
MATCH (b)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country2:PLACE {name : CAST("China", "STRING")})
WITH DISTINCT a, b
MATCH (b)-[k2:KNOWS]-(c:PERSON), (c)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country3:PLACE {name : CAST("China", "STRING")})
WHERE b.id < c.id
  AND CAST("2012-10-19T00:00:00", "TIMESTAMP") <= k2.creationDate
  AND k2.creationDate <= CAST("2013-01-19T00:00:00", "TIMESTAMP")
WITH DISTINCT a, b, c
MATCH (c)-[k3:KNOWS]-(a)
WHERE CAST("2012-10-19T00:00:00", "TIMESTAMP") <= k3.creationDate
  AND k3.creationDate <= CAST("2013-01-19T00:00:00", "TIMESTAMP")
WITH DISTINCT a, b, c
RETURN count(*) AS count;
