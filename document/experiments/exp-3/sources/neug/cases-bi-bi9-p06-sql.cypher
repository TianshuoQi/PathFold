MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)
WHERE post.creationDate >= TIMESTAMP('2012-08-29')
  AND post.creationDate <= TIMESTAMP('2012-11-22')
  AND reply.creationDate >= TIMESTAMP('2012-08-29')
  AND reply.creationDate <= TIMESTAMP('2012-11-22')
RETURN
  person.id,
  person.firstName,
  person.lastName,
  count(DISTINCT post) AS threadCount,
  count(DISTINCT reply) AS messageCount
ORDER BY messageCount DESC, person.id ASC
LIMIT 100