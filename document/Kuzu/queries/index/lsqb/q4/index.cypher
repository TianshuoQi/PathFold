ALTER TABLE Post ADD q4_msg_cnt INT64 DEFAULT 0;
ALTER TABLE Comment ADD q4_msg_cnt INT64 DEFAULT 0;
MATCH (message:Post)
WITH message,
     count { MATCH (message)<-[:Person_likes_Post]-(:Person) } AS likeCount,
     count { MATCH (message)<-[:Comment_replyOf_Post]-(:Comment) } AS replyCount
SET message.q4_msg_cnt = likeCount * replyCount;

MATCH (message:Comment)
WITH message,
     count { MATCH (message)<-[:Person_likes_Comment]-(:Person) } AS likeCount,
     count { MATCH (message)<-[:Comment_replyOf_Comment]-(:Comment) } AS replyCount
SET message.q4_msg_cnt = likeCount * replyCount;
