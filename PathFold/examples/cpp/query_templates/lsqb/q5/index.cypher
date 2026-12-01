DROP TABLE IF EXISTS q5_index;
CREATE REL TABLE q5_index(
  FROM Post TO Tag,
  FROM Comment TO Tag,
  q5_count INT64 DEFAULT 0
);
FILL q5_index() FROM (
  MATCH (tag1:Tag)<-[:Post_hasTag_Tag]-(message:Post)<-[:Comment_replyOf_Post]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  WHERE id(tag1) <> id(tag2)
  RETURN message.PostId, tag2.TagId, count(*) AS q5_count
);
FILL q5_index() FROM (
  MATCH (tag1:Tag)<-[:Comment_hasTag_Tag]-(message:Comment)<-[:Comment_replyOf_Comment]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  WHERE id(tag1) <> id(tag2)
  RETURN message.CommentId, tag2.TagId, count(*) AS q5_count
);
