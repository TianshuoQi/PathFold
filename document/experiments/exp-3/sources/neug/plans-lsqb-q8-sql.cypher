// Count only Tag1 <- Message <- Comment paths after the Q8 anti-edge.
// Comment -> Tag2 remains online, including its edge multiplicity.
DROP TABLE IF EXISTS q8_index;
CREATE REL TABLE q8_index(
  FROM Comment TO Tag,
  q8_count INT64 DEFAULT 0
);
FILL q8_index() FROM (
  MATCH (tag1:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message:Post:Comment)<-[:Comment_replyOf_Post|:Comment_replyOf_Comment]-(comment:Comment)
  WHERE NOT EXISTS { MATCH (comment)-[:Comment_hasTag_Tag]->(tag1) }
  RETURN comment.CommentId, tag1.TagId, count(*) AS q8_count
);
