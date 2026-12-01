// Cypher counterpart of TigerGraph BI17's @@Forum2Creator map:
// for each (forum1, person1), retain the earliest tagged message1.
MATCH (tag:TAG {name: '{}'})
MATCH (message1:COMMENT:POST)-[:HASTAG]->(tag)
MATCH (message1)-[:HASCREATOR]->(person1:PERSON)
MATCH (message1)-[:REPLYOF*0..4294967295]->(post1:POST)
MATCH (forum1:FORUM)-[:CONTAINEROF]->(post1)
WITH tag, forum1, person1,
     min(message1.creationDate) AS firstMessage1CreationDate

// Find tagged reply pairs whose two creators share forum1.
MATCH (forum1)-[:HASMEMBER]->(person2:PERSON)<-[:HASCREATOR]-(comment:COMMENT)
MATCH (comment)-[:HASTAG]->(tag)
MATCH (comment)-[:REPLYOF]->(message2:COMMENT:POST)
MATCH (message2)-[:HASTAG]->(tag)
MATCH (message2)-[:HASCREATOR]->(person3:PERSON)
MATCH (forum1)-[:HASMEMBER]->(person3)
MATCH (message2)-[:REPLYOF*0..4294967295]->(post2:POST)
MATCH (forum2:FORUM)-[:CONTAINEROF]->(post2)
WHERE person2 <> person3
  AND forum1 <> forum2
  AND firstMessage1CreationDate + INTERVAL('{} HOURS') < message2.creationDate

// TigerGraph's m2.@hasMember exclusion for forum2.
OPTIONAL MATCH (forum2)-[person1Forum2Member:HASMEMBER]->(person1)
WITH person1, message2, person1Forum2Member
WHERE person1Forum2Member IS NULL
RETURN person1.id, count(DISTINCT message2) AS messageCount
ORDER BY messageCount DESC, person1.id ASC
LIMIT 10
