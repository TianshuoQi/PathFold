MATCH (tag:TAG)-[:HASTYPE]->(:TAGCLASS {name: '{}'})
WITH tag, TIMESTAMP('{}') AS startDate
OPTIONAL MATCH (message1:COMMENT:POST)-[:HASTAG]->(tag)
  WHERE startDate <= message1.creationDate
    AND message1.creationDate < startDate + INTERVAL('100 DAYS')
WITH tag, startDate, count(message1) AS countWindow1
OPTIONAL MATCH (message2:COMMENT:POST)-[:HASTAG]->(tag)
  WHERE startDate + INTERVAL('100 DAYS') <= message2.creationDate
    AND message2.creationDate < startDate + INTERVAL('200 DAYS')
WITH
  tag,
  countWindow1,
  count(message2) AS countWindow2
RETURN
  tag.name,
  countWindow1,
  countWindow2,
  CASE
    WHEN countWindow1 > countWindow2 THEN countWindow1 - countWindow2
    ELSE countWindow2 - countWindow1
  END AS diff
ORDER BY
  diff DESC,
  tag.name ASC
LIMIT 100
