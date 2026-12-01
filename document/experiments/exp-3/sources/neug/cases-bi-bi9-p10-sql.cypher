MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)
WHERE post.creationDate >= TIMESTAMP('2012-09-04')
  AND post.creationDate <= TIMESTAMP('2012-11-30')
  AND reply.creationDate >= TIMESTAMP('2012-09-04')
  AND reply.creationDate <= TIMESTAMP('2012-11-30')
RETURN
  person.id,
  person.firstName,
  person.lastName,
  count(DISTINCT post) AS threadCount,
  count(DISTINCT reply) AS messageCount
ORDER BY messageCount DESC, person.id ASC
LIMIT 100