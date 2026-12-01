DROP TABLE IF EXISTS q8_index;
CREATE REL TABLE q8_index(
  FROM Comment TO Tag,
  q8_count INT64 DEFAULT 0
);
FILL q8_index() FROM (
  MATCH (tag1:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message:Post:Comment)<-[:Comment_replyOf_Post|:Comment_replyOf_Comment]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  WHERE NOT (comment)-[:Comment_hasTag_Tag]->(tag1)
    AND id(tag1) <> id(tag2)
  RETURN comment.CommentId, tag1.TagId, count(tag2) AS q8_count
);
