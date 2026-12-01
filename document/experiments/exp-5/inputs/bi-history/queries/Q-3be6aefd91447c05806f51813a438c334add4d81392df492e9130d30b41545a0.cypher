MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)
WHERE post.creationDate >= CAST("2012-08-30T00:00:00", "TIMESTAMP")
  AND post.creationDate <= CAST("2012-12-08T00:00:00", "TIMESTAMP")
  AND reply.creationDate >= CAST("2012-08-30T00:00:00", "TIMESTAMP")
  AND reply.creationDate <= CAST("2012-12-08T00:00:00", "TIMESTAMP")
RETURN
  person.id,
  person.firstName,
  person.lastName,
  count(DISTINCT post) AS threadCount,
  count(DISTINCT reply) AS messageCount
ORDER BY messageCount DESC, person.id ASC
LIMIT 100
