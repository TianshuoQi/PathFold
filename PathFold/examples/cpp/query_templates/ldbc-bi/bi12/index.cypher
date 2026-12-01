ALTER TABLE PERSON DROP IF EXISTS bi12MessageCount;
ALTER TABLE PERSON ADD IF NOT EXISTS bi12MessageCount INT64 DEFAULT 0;

FILL PERSON(bi12MessageCount) FROM (
  MATCH (person:PERSON)<-[:HASCREATOR]-(message:COMMENT:POST)-[:REPLYOF*0..]->(post:POST)
  WHERE message.content IS NOT NULL
    AND message.content <> ''
    AND message.length < $lengthThreshold
    AND message.creationDate > $startDate
    AND post.language IN $languages
  RETURN
    person.id,
    count(message) AS bi12MessageCount
);
