// Store the full Q8 path count per ordered Tag1 -> Tag2 pair.
// The anti-edge and both tag-edge multiplicities are part of setup.
// Reuse a validated table. Replace an existing table only for an explicit rebuild.
// Avoid DROP TABLE IF EXISTS: Kuzu 0.10 crashes when the table is absent.
CREATE REL TABLE LSQB_Q8_TAG_PAIR(FROM Tag TO Tag, pathCount INT64);
MATCH (tag1:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message)
      <-[:Comment_replyOf_Post|:Comment_replyOf_Comment]-(comment:Comment)
      -[:Comment_hasTag_Tag]->(tag2:Tag)
WHERE NOT EXISTS { MATCH (comment)-[:Comment_hasTag_Tag]->(tag1) }
  AND tag1 <> tag2
WITH tag1, tag2, count(*) AS pathCount
CREATE (tag1)-[:LSQB_Q8_TAG_PAIR {pathCount:pathCount}]->(tag2);
