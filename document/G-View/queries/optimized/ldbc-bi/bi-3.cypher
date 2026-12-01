MATCH (:TagClass {name:$tagClass})<-[:HAS_TYPE]-(:Tag)<-[:HAS_TAG]-(message:Message)
WITH collect(DISTINCT id(message)) AS messageIds
WITH messageIds,
     apoc.map.fromPairs([mid IN messageIds | [toString(mid),true]]) AS selectedMessages
CALL (selectedMessages) {
  UNWIND $VR AS row
  WITH selectedMessages,row WHERE selectedMessages[toString(row[1])]=true
  RETURN apoc.map.fromPairs(collect([toString(row[1]),row[0]])) AS roots
}
CALL {
  UNWIND $VPERSON_COUNTRY AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]),row[1]])) AS personCountries
}
UNWIND messageIds AS mid
MATCH (message:Message) WHERE id(message)=mid
MATCH (post:Post) WHERE id(post)=roots[toString(mid)]
MATCH (post)<-[:CONTAINER_OF]-(forum:Forum)-[:HAS_MODERATOR]->(person:Person)
MATCH (country:Country {name:$country})
WHERE personCountries[toString(id(person))]=id(country)
WITH forum,person,count(DISTINCT message) AS messageCount
RETURN forum.id AS forumId,forum.title AS forumTitle,forum.creationDate AS forumCreationDate,
       person.id AS personId,messageCount
ORDER BY messageCount DESC,forumId ASC LIMIT 20
