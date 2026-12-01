CYPHER runtime=slotted

MATCH
  (:TagClass {name: $tagClass})<-[:HAS_TYPE]-(:Tag)<-[:HAS_TAG]-
  (message:Message)
WITH DISTINCT message
MATCH
  (message)-[:REPLY_OF*0..]->(post:Post)<-[:CONTAINER_OF]-
  (forum:Forum)-[:HAS_MODERATOR]->(person:Person)-[:IS_LOCATED_IN]->
  (:City)-[:IS_PART_OF]->(:Country {name: $country})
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
