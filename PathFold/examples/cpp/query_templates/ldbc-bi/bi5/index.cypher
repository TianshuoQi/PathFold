ALTER TABLE COMMENT ADD IF NOT EXISTS likeCount INT64;
ALTER TABLE COMMENT ADD IF NOT EXISTS replyCount INT64;
ALTER TABLE POST ADD IF NOT EXISTS likeCount INT64;
ALTER TABLE POST ADD IF NOT EXISTS replyCount INT64;
FILL /* parallel_index_task: bi5_comment_likes */ COMMENT(likeCount) FROM (MATCH (message:COMMENT)<-[:LIKES]-(liker:PERSON) RETURN message.id, count(liker));
FILL /* parallel_index_task: bi5_comment_replies */ COMMENT(replyCount) FROM (MATCH (message:COMMENT)<-[:REPLYOF]-(reply:COMMENT) RETURN message.id, count(reply));
FILL /* parallel_index_task: bi5_post_likes */ POST(likeCount) FROM (MATCH (message:POST)<-[:LIKES]-(liker:PERSON) RETURN message.id, count(liker));
FILL /* parallel_index_task: bi5_post_replies */ POST(replyCount) FROM (MATCH (message:POST)<-[:REPLYOF]-(reply:COMMENT) RETURN message.id, count(reply));
