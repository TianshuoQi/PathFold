MATCH (tag:TAG {name: $tag})
MATCH (comment:COMMENT)-[:HASTAG]->(tag)
MATCH (comment)-[:HASCREATOR]->(person2:PERSON)<-[:HASMEMBER]-(forum1:FORUM)
MATCH (comment)-[:REPLYOF]->(message2:POST:COMMENT)
MATCH (message2)-[:HASTAG]->(tag)
MATCH (message2)-[:HASCREATOR]->(person3:PERSON)<-[:HASMEMBER]-(forum1)
WHERE person2 <> person3
WITH DISTINCT tag, forum1, message2,
     message2.creationDate AS message2CreationDate

MATCH (message2)-[:REPLYOF*0..]->(post2:POST)<-[:CONTAINEROF]-(forum2:FORUM)
WHERE forum1 <> forum2
WITH DISTINCT tag, forum1, forum2, message2, message2CreationDate

MATCH (message1:POST:COMMENT)-[:HASTAG]->(tag)
MATCH (message1)-[:HASCREATOR]->(person1:PERSON)
WHERE CAST(message1.creationDate AS TIMESTAMP)
      + duration(CAST($delta AS STRING) + ' hours')
      < CAST(message2CreationDate AS TIMESTAMP)
OPTIONAL MATCH (forum2)-[person1Forum2Member:HASMEMBER]->(person1)
WITH forum1, message1, person1, message2, person1Forum2Member
WHERE person1Forum2Member IS NULL
WITH DISTINCT forum1, message1, person1, message2

MATCH (message1)-[:REPLYOF*0..]->(post1:POST)<-[:CONTAINEROF]-(forum1)
WITH DISTINCT person1, message2
RETURN person1.id AS personId, count(DISTINCT message2) AS messageCount
ORDER BY messageCount DESC, personId ASC
LIMIT 10
