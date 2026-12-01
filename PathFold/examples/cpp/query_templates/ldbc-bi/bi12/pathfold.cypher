MATCH (person:PERSON)
OPTIONAL MATCH (person)<-[:HASCREATOR]-(message:COMMENT:POST)-[:REPLYOF*0..]->(post:POST)
WHERE message.content IS NOT NULL
  AND message.content <> ''
  AND message.length < $lengthThreshold
  AND message.creationDate > $startDate
  AND post.language IN $languages
WITH
  person,
  count(message) AS messageCount
RETURN
  messageCount,
  count(person) AS personCount
ORDER BY
  personCount DESC,
  messageCount DESC
