/* index_step: bi5__001 */
/* access_mode: schema */
ALTER TABLE COMMENT ADD IF NOT EXISTS likeCount INT64 DEFAULT 0;


/* index_step: bi5__002 */
/* access_mode: schema */
ALTER TABLE POST ADD IF NOT EXISTS likeCount INT64 DEFAULT 0;


/* index_step: bi5__003 */
/* access_mode: schema */
ALTER TABLE COMMENT ADD IF NOT EXISTS replyCount INT64 DEFAULT 0;


/* index_step: bi5__004 */
/* access_mode: schema */
ALTER TABLE POST ADD IF NOT EXISTS replyCount INT64 DEFAULT 0;


/* index_step: bi5__005 */
/* access_mode: update */
/* parallel_index_task: bi5__005 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL COMMENT(likeCount) FROM (
MATCH (message:COMMENT)<-[:LIKES]-(liker:PERSON)
RETURN message.id, count(liker));


/* index_step: bi5__006 */
/* access_mode: update */
/* parallel_index_task: bi5__006 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL POST(likeCount) FROM (
MATCH (message:POST)<-[:LIKES]-(liker:PERSON)
RETURN message.id, count(liker));


/* index_step: bi5__007 */
/* access_mode: update */
/* parallel_index_task: bi5__007 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL COMMENT(replyCount) FROM (
MATCH (message:COMMENT)<-[:REPLYOF]-(reply:COMMENT)
RETURN message.id, count(reply));


/* index_step: bi5__008 */
/* access_mode: update */
/* parallel_index_task: bi5__008 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL POST(replyCount) FROM (
MATCH (message:POST)<-[:REPLYOF]-(reply:COMMENT)
RETURN message.id, count(reply));