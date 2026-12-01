// Count only Message <- Comment -> Tag2 paths, grouped by Message and Tag2.
// Message -> Tag1 and tag1 <> tag2 remain online. Post and Comment share one
// logical relationship table with two source endpoint types.
DROP TABLE IF EXISTS q5_index;
CREATE REL TABLE q5_index(
  FROM Post TO Tag,
  FROM Comment TO Tag,
  q5_count INT64 DEFAULT 0
);
// Select each physical endpoint table explicitly: a group-level FILL would
// replay each source query into both endpoint types when primary keys overlap.
FILL q5_index_Post_Tag() FROM (
  MATCH (message:Post)<-[:Comment_replyOf_Post]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  RETURN message.PostId, tag2.TagId, count(*) AS q5_count
);
FILL q5_index_Comment_Tag() FROM (
  MATCH (message:Comment)<-[:Comment_replyOf_Comment]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  RETURN message.CommentId, tag2.TagId, count(*) AS q5_count
);
