// Count source paths for this date, length threshold and language list.
MATCH (person:Person) SET person.bi12MessageCount = 0;
MATCH (person:Person)<-[:HAS_CREATOR]-(message:Message)-[:REPLY_OF*0..]->(post:Post)
WHERE message.content IS NOT NULL AND message.length < $lengthThreshold
  AND message.creationDate > $startDate AND post.language IN $languages
WITH person, count(message) AS messageCount
SET person.bi12MessageCount = messageCount;
