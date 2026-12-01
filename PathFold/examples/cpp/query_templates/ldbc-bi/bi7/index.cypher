ALTER TABLE TAG DROP IF EXISTS bi7Count;
ALTER TABLE TAG ADD IF NOT EXISTS bi7Count INT64 DEFAULT 0;

FILL TAG(bi7Count) FROM (
  MATCH (tag:TAG {name: $tag})<-[:HASTAG]-(message:COMMENT:POST)<-[:REPLYOF]-(comment:COMMENT)-[:HASTAG]->(relatedTag:TAG)
  WHERE NOT (comment)-[:HASTAG]->(tag)
  RETURN
    relatedTag.id,
    count(DISTINCT comment) AS bi7Count
);
