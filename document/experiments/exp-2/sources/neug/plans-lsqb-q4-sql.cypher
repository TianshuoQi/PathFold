/* index_step: q4__001 */
/* access_mode: schema */
ALTER TABLE Post ADD IF NOT EXISTS q4_msg_cnt int64 DEFAULT 0;


/* index_step: q4__002 */
/* access_mode: schema */
ALTER TABLE Comment ADD IF NOT EXISTS q4_msg_cnt int64 DEFAULT 0;


/* index_step: q4__003 */
/* access_mode: update */
/* parallel_index_task: q4__003 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Post(q4_msg_cnt) FROM (
  MATCH (message:Post)<-[:Person_likes_Post]-(:Person),
        (message)<-[:Comment_replyOf_Post]-(:Comment)
  RETURN message.PostId, count(*) AS cnt
);


/* index_step: q4__004 */
/* access_mode: update */
/* parallel_index_task: q4__004 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Comment(q4_msg_cnt) FROM (
  MATCH (message:Comment)<-[:Person_likes_Comment]-(:Person),
        (message)<-[:Comment_replyOf_Comment]-(:Comment)
  RETURN message.CommentId, count(*) AS cnt
);