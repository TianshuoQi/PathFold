MATCH (person1:PERSON)<-[:HASCREATOR]-(message1:COMMENT:POST)-[:REPLYOF*0..]->(post1:POST)<-[:CONTAINEROF]-(forum1:FORUM)
MATCH (message1)-[:HASTAG]->(tag:TAG {name: '{}'})
WITH DISTINCT person1, forum1, tag, message1.creationDate AS message1CreationDate
MATCH (forum1)-[:HASMEMBER]->(person2:PERSON)<-[:HASCREATOR]-(comment:COMMENT)-[:REPLYOF]->(message2:COMMENT:POST)-[:HASCREATOR]->(person3:PERSON)
MATCH (forum1)-[:HASMEMBER]->(person3)
MATCH (comment)-[:HASTAG]->(tag)
MATCH (message2)-[:HASTAG]->(tag)
WHERE person2 <> person3
  AND message2.creationDate > message1CreationDate + INTERVAL('{} HOURS')
WITH DISTINCT person1, forum1, message2
MATCH (message2)-[:REPLYOF*0..]->(post2:POST)<-[:CONTAINEROF]-(forum2:FORUM)
WHERE forum1 <> forum2
WITH DISTINCT person1, message2, forum2
OPTIONAL MATCH (forum2)-[:HASMEMBER]->(member:PERSON)
WITH person1, message2, forum2,
     sum(CASE WHEN member.id = person1.id THEN 1 ELSE 0 END) AS membershipCount
WHERE membershipCount = 0
RETURN person1.id, count(DISTINCT message2) AS messageCount
ORDER BY messageCount DESC, person1.id ASC
LIMIT 10
