/* index_step: q7__001 */
/* access_mode: schema */
ALTER TABLE Post ADD IF NOT EXISTS q7_like_cnt int64 DEFAULT 0;


/* index_step: q7__002 */
/* access_mode: schema */
ALTER TABLE Post ADD IF NOT EXISTS q7_reply_count int64 DEFAULT 0;


/* index_step: q7__003 */
/* access_mode: schema */
ALTER TABLE Comment ADD IF NOT EXISTS q7_like_cnt int64 DEFAULT 0;


/* index_step: q7__004 */
/* access_mode: schema */
ALTER TABLE Comment ADD IF NOT EXISTS q7_reply_count int64 DEFAULT 0;


/* index_step: q7__005 */
/* access_mode: update */
/* parallel_index_task: q7__005 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Post(q7_like_cnt) FROM (
  MATCH (message:Post)<-[:Person_likes_Post]-(liker:Person)
  RETURN message.PostId, count(liker) AS like_cnt
);


/* index_step: q7__006 */
/* access_mode: update */
/* parallel_index_task: q7__006 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Post(q7_reply_count) FROM (
  MATCH (message:Post)<-[:Comment_replyOf_Post]-(comment:Comment)
  RETURN message.PostId, count(comment) AS reply_count
);


/* index_step: q7__007 */
/* access_mode: update */
/* parallel_index_task: q7__007 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Comment(q7_like_cnt) FROM (
  MATCH (message:Comment)<-[:Person_likes_Comment]-(liker:Person)
  RETURN message.CommentId, count(liker) AS like_cnt
);


/* index_step: q7__008 */
/* access_mode: update */
/* parallel_index_task: q7__008 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Comment(q7_reply_count) FROM (
  MATCH (message:Comment)<-[:Comment_replyOf_Comment]-(comment:Comment)
  RETURN message.CommentId, count(comment) AS reply_count
);