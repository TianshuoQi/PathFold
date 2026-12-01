MATCH (a:PERSON)-[:ISLOCATEDIN]->(cityA:PLACE)-[:ISPARTOF]->(country:PLACE {name: $country}),
      (a)-[k1:KNOWS]-(b:PERSON)
WHERE cityA.type = 'City'
  AND country.type = 'Country'
  AND a.id < b.id
  AND CAST($startDate AS TIMESTAMP) <= CAST(k1.creationDate AS TIMESTAMP)
  AND CAST(k1.creationDate AS TIMESTAMP) <= CAST($endDate AS TIMESTAMP)
WITH DISTINCT country, a, b
MATCH (b)-[:ISLOCATEDIN]->(cityB:PLACE)-[:ISPARTOF]->(country)
WHERE cityB.type = 'City'
WITH DISTINCT country, a, b
MATCH (b)-[k2:KNOWS]-(c:PERSON),
      (c)-[:ISLOCATEDIN]->(cityC:PLACE)-[:ISPARTOF]->(country)
WHERE cityC.type = 'City'
  AND b.id < c.id
  AND CAST($startDate AS TIMESTAMP) <= CAST(k2.creationDate AS TIMESTAMP)
  AND CAST(k2.creationDate AS TIMESTAMP) <= CAST($endDate AS TIMESTAMP)
WITH DISTINCT a, b, c
MATCH (c)-[k3:KNOWS]-(a)
WHERE CAST($startDate AS TIMESTAMP) <= CAST(k3.creationDate AS TIMESTAMP)
  AND CAST(k3.creationDate AS TIMESTAMP) <= CAST($endDate AS TIMESTAMP)
WITH DISTINCT a, b, c
RETURN count(*) AS count
