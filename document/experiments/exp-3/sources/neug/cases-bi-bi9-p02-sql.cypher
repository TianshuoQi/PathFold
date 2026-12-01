MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)
WHERE post.creationDate >= TIMESTAMP('2012-09-02')
  AND post.creationDate <= TIMESTAMP('2012-12-05')
  AND reply.creationDate >= TIMESTAMP('2012-09-02')
  AND reply.creationDate <= TIMESTAMP('2012-12-05')
RETURN
  person.id,
  person.firstName,
  person.lastName,
  count(DISTINCT post) AS threadCount,
  count(DISTINCT reply) AS messageCount
ORDER BY messageCount DESC, person.id ASC
LIMIT 100