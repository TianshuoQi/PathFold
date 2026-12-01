FILL TAG({}) FROM (
MATCH (tag:TAG {name: {}})
MATCH (comment:COMMENT)-[:REPLYOF]->(message)-[:HASTAG]->(tag)
MATCH (comment)-[:HASTAG]->(relatedTag:TAG)
MATCH (comment)-[:HASTAG]->(commentTag:TAG)
WITH
  tag,
  relatedTag,
  comment,
  sum(CASE WHEN commentTag.id = tag.id THEN 1 ELSE 0 END) AS originalTagCount
WHERE originalTagCount = 0
RETURN relatedTag.id, count(DISTINCT comment) AS {}
);
