// Count source paths for this date, length threshold and language list.
MATCH (person:PERSON) SET person.bi12MessageCount = 0;
MATCH (person:PERSON)<-[:HASCREATOR]-(message:POST:COMMENT)-[:REPLYOF*0..]->(post:POST)
WHERE message.content IS NOT NULL AND message.length < $lengthThreshold
  AND message.creationDate > $startDate AND post.language IN $languages
WITH person, count(message) AS messageCount
SET person.bi12MessageCount = messageCount;
