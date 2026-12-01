MATCH
  (:TagClass {name: $tagClass})<-[:HAS_TYPE]-(:Tag)<-[:HAS_TAG]-
  (message:Message)
WITH DISTINCT message MATCH (message)-[cico_r1:ROOT_POST]->(post:Post), (forum:Forum)-[cico_r2:CONTAINER_OF]->(post), (forum)-[cico_r3:HAS_MODERATOR]->(person:Person) WHERE (person.countryName = $country) RETURN forum.id, forum.title, forum.creationDate, person.id, count(DISTINCT message) AS messageCount ORDER BY messageCount DESC, forum.id LIMIT 20;
