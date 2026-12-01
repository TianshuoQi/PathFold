/* index_step: q1__001 */
/* access_mode: schema */
ALTER TABLE Tag ADD IF NOT EXISTS lsqb_q1_type_count int64 DEFAULT 0;


/* index_step: q1__002 */
/* access_mode: schema */
ALTER TABLE Comment ADD IF NOT EXISTS lsqb_q1_comment_count int64 DEFAULT 0;


/* index_step: q1__003 */
/* access_mode: schema */
ALTER TABLE Post ADD IF NOT EXISTS lsqb_q1_post_count int64 DEFAULT 0;


/* index_step: q1__004 */
/* access_mode: schema */
ALTER TABLE Forum ADD IF NOT EXISTS lsqb_q1_path_count int64 DEFAULT 0;


/* index_step: q1__005 */
/* access_mode: update */
FILL Tag(lsqb_q1_type_count) FROM (
  MATCH (tag:Tag)-[:Tag_hasType_TagClass]->(tagClass:TagClass)
  RETURN tag.TagId, count(tagClass) AS type_count
);


/* index_step: q1__006 */
/* access_mode: update */
FILL Comment(lsqb_q1_comment_count) FROM (
  MATCH (comment:Comment)-[:Comment_hasTag_Tag]->(tag:Tag)
  RETURN comment.CommentId, sum(tag.lsqb_q1_type_count) AS comment_count
);


/* index_step: q1__007 */
/* access_mode: update */
FILL Post(lsqb_q1_post_count) FROM (
  MATCH (post:Post)<-[:Comment_replyOf_Post]-(comment:Comment)
  RETURN post.PostId, sum(comment.lsqb_q1_comment_count) AS post_count
);


/* index_step: q1__008 */
/* access_mode: update */
FILL Forum(lsqb_q1_path_count) FROM (
  MATCH (forum:Forum)-[:Forum_containerOf_Post]->(:Post)
        <-[:Comment_replyOf_Post]-(:Comment)-[:Comment_hasTag_Tag]->(:Tag)
        -[:Tag_hasType_TagClass]->(:TagClass)
  RETURN forum.ForumId, count(*) AS path_count
);