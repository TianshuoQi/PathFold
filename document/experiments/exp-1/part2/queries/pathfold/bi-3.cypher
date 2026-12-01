MATCH (:TagClass {name: $tagClass})<-[:HAS_TYPE]-(:Tag)<-[:HAS_TAG]-(message:Message)
WITH DISTINCT message
MATCH (message)-[:ROOT_POST]->(post:Post)<-[:CONTAINER_OF]-
  (forum:Forum)-[:HAS_MODERATOR]->(person:Person)-[:BI11_PERSON_COUNTRY]->(:Country {name: $country})
RETURN
  forum.id,
  forum.title,
  forum.creationDate,
  person.id,
  count(DISTINCT message) AS messageCount
ORDER BY
  messageCount DESC,
  forum.id ASC
LIMIT 20
