MATCH (tag:Tag {name: $tag})<-[:HAS_TAG]-(tagged:Message)
WITH apoc.map.fromPairs(collect([toString(id(tagged)), true])) AS relevant
CALL (relevant) {
  UNWIND $VG AS row
  WITH row WHERE relevant[toString(row[1])] = true
  RETURN apoc.map.fromPairs(collect([toString(row[1]), row[0]])) AS forums
}
MATCH
  (tag:Tag {name: $tag}),
  (person1:Person)<-[:HAS_CREATOR]-(message1:Message),
  (message1)-[:HAS_TAG]->(tag)
WITH *, forums[toString(id(message1))] AS forum1Id
MATCH (forum1:Forum) WHERE id(forum1) = forum1Id
MATCH
  (forum1)<-[member2:HAS_MEMBER]->(person2:Person)<-[:HAS_CREATOR]-(comment:Comment)-[:HAS_TAG]->(tag),
  (forum1)<-[member3:HAS_MEMBER]->(person3:Person)<-[:HAS_CREATOR]-(message2:Message),
  (comment)-[:REPLY_OF]->(message2)
WHERE message1 <> comment
WITH *, forums[toString(id(message2))] AS forum2Id
MATCH (forum2:Forum) WHERE id(forum2) = forum2Id
MATCH (comment)-[:HAS_TAG]->(tag)
MATCH (message2)-[:HAS_TAG]->(tag)
WHERE forum1 <> forum2
  AND message2.creationDate > message1.creationDate + duration({hours: $delta})
  AND NOT (forum2)-[:HAS_MEMBER]->(person1)
RETURN person1.id, count(DISTINCT message2) AS messageCount
ORDER BY messageCount DESC, person1.id ASC
LIMIT 10
