/* index_step: q5__001 */
/* access_mode: schema */
DROP TABLE IF EXISTS q5_index;


/* index_step: q5__002 */
/* access_mode: schema */
CREATE REL TABLE q5_index(
  FROM Post TO Tag,
  FROM Comment TO Tag,
  q5_count INT64 DEFAULT 0
);


/* index_step: q5__003 */
/* access_mode: update */
/* parallel_index_task: q5__003 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL q5_index_Post_Tag() FROM (
  MATCH (message:Post)<-[:Comment_replyOf_Post]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  RETURN message.PostId, tag2.TagId, count(*) AS q5_count
);


/* index_step: q5__004 */
/* access_mode: update */
/* parallel_index_task: q5__004 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL q5_index_Comment_Tag() FROM (
  MATCH (message:Comment)<-[:Comment_replyOf_Comment]-(comment:Comment)-[:Comment_hasTag_Tag]->(tag2:Tag)
  RETURN message.CommentId, tag2.TagId, count(*) AS q5_count
);