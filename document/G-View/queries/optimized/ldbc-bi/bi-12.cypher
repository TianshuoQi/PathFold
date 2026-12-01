CALL () {
  UNWIND $VR AS rootRow
  MATCH (message:Message) WHERE id(message) = rootRow[1]
    AND message.content IS NOT NULL AND message.length < $lengthThreshold
    AND message.creationDate > $startDate
  MATCH (post:Post) WHERE id(post) = rootRow[0] AND post.language IN $languages
  RETURN apoc.map.fromPairs(collect([toString(id(message)), true])) AS rootInLanguage
}
MATCH (person:Person)
OPTIONAL MATCH (person)<-[:HAS_CREATOR]-(message:Message)
WHERE message.content IS NOT NULL AND message.length < $lengthThreshold
  AND message.creationDate > $startDate AND rootInLanguage[toString(id(message))] = true
WITH person, count(message) AS messageCount
RETURN messageCount, count(person) AS personCount
ORDER BY personCount DESC, messageCount DESC
