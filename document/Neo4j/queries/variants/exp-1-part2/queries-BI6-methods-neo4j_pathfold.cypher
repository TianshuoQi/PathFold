CYPHER runtime=slotted

MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(message1:Message)-[:HAS_CREATOR]->(person1:Person)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:Person)
WITH person1, collect(DISTINCT person2) AS likers
RETURN
  person1.id,
  reduce(
    authorityScore = 0,
    person2 IN likers |
      authorityScore + coalesce(person2.likeCount, 0)
  ) AS authorityScore
ORDER BY
  authorityScore DESC,
  person1.id ASC
LIMIT 100
