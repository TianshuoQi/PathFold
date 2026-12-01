CYPHER runtime=slotted

MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(message1:Message)-[:HAS_CREATOR]->(person1:Person)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:Person)
WITH DISTINCT person1, person2
CALL (person2) {
  OPTIONAL MATCH (person2)<-[:HAS_CREATOR]-(:Message)<-[like:LIKES]-(:Person)
  RETURN count(like) AS likerScore
}
RETURN
  person1.id,
  sum(likerScore) AS authorityScore
ORDER BY
  authorityScore DESC,
  person1.id ASC
LIMIT 100
