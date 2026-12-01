MATCH (person:PERSON)-[idx:{}]->(tag:TAG)
WITH
  person.id AS personId,
  tag.name AS tagName,
  idx.messageCount AS messageCount
WHERE messageCount > 0
RETURN
  personId,
  tagName,
  messageCount
ORDER BY
  messageCount DESC,
  tagName ASC,
  personId ASC
LIMIT 100;
