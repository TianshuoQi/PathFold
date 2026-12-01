MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)
WHERE post.creationDate >= TIMESTAMP('{}')
  AND post.creationDate <= TIMESTAMP('{}')
  AND reply.creationDate >= TIMESTAMP('{}')
  AND reply.creationDate <= TIMESTAMP('{}')
RETURN
  person.id,
  person.firstName,
  person.lastName,
  count(DISTINCT post) AS threadCount,
  count(DISTINCT reply) AS messageCount
ORDER BY messageCount DESC, person.id ASC
LIMIT 100
