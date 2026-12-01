MATCH ()-[knows:KNOWS]-()
REMOVE knows.sameCountryId;

MATCH (person1:Person)-[knows:KNOWS]-(person2:Person),
      (person1)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country1:Country)
WITH DISTINCT person2, knows, country1
MATCH (person2)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country2:Country)
WHERE country1.id = country2.id
WITH DISTINCT knows, country1
SET knows.sameCountryId = country1.id;
