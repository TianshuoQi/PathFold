MATCH (person:PERSON { id: 21990232561503 })-[:KNOWS*1..2]-(friend)
WITH DISTINCT friend
WHERE friend.id <> 21990232561503
MATCH (friend)<-[membership:HASMEMBER]-(forum)
WHERE membership.joinDate > TIMESTAMP('2012-08-22 00:00:00')
WITH friend, forum, membership
OPTIONAL MATCH (friend)<-[:HASCREATOR]-(post:POST)<-[:CONTAINEROF]-(forum)
WITH forum, membership, count(post) AS memberPostCount
WITH forum, sum(memberPostCount) AS postCount
ORDER BY postCount DESC, forum.id ASC
LIMIT 20
RETURN forum.title as name, postCount