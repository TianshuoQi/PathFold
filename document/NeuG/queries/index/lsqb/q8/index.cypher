// Store the full Q8 path count per ordered Tag1 -> Tag2 pair.
// The anti-edge and both tag-edge multiplicities are part of setup.
// Comment has Tag2, so the anti-edge already implies Tag1 != Tag2.
// Group vertices before projecting primary keys to avoid per-path ID reads.
// Reuse a validated table. This entry creates the index on a prepared copy.
CREATE REL TABLE q8_tag_pair_index(FROM Tag TO Tag, pathCount INT64 DEFAULT 0);
FILL q8_tag_pair_index() FROM (
  MATCH (tag1:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message:Post:Comment)
        <-[:Comment_replyOf_Post|:Comment_replyOf_Comment]-(comment:Comment)
        -[:Comment_hasTag_Tag]->(tag2:Tag)
  WHERE NOT EXISTS { MATCH (comment)-[:Comment_hasTag_Tag]->(tag1) }
  WITH tag1, tag2, count(*) AS pathCount
  RETURN tag1.TagId, tag2.TagId, pathCount
);
