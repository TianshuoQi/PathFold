FILL PERSON({}) FROM (
  MATCH (person:PERSON)<-[:HASCREATOR]-(message:COMMENT:POST)-[:REPLYOF*0..]->(post:POST)
  WHERE message.content IS NOT NULL
    AND message.content <> ''
    AND message.length < {}
    AND message.creationDate > {}
    AND post.language IN {}
  WITH person.id AS personId, count(message) AS messageCount
  RETURN personId, messageCount AS {}
);
