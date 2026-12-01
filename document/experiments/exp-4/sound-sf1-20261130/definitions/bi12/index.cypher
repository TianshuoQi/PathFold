// Rebuild for the requested start date, length threshold and language list.
// Counts source paths exactly. Do not replace this with DISTINCT endpoints.
ALTER TABLE PERSON ADD IF NOT EXISTS bi12MessageCount INT64 DEFAULT 0;
MATCH (person:PERSON) SET person.bi12MessageCount = 0;
FILL PERSON(bi12MessageCount) FROM (
  MATCH (person:PERSON)<-[:HASCREATOR]-(message:COMMENT:POST)-[:REPLYOF*0..]->(post:POST)
  WHERE message.content IS NOT NULL
    AND message.length < 10
    AND message.creationDate > TIMESTAMP('2010-04-02 00:00:00')
    AND post.language IN CAST(['en','zh','es'] AS STRING[])
  RETURN person.id, count(message)
);
