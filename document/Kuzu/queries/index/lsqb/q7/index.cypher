ALTER TABLE Post ADD q7_like_cnt INT64 DEFAULT 0;
ALTER TABLE Post ADD q7_reply_count INT64 DEFAULT 0;
ALTER TABLE Comment ADD q7_like_cnt INT64 DEFAULT 0;
ALTER TABLE Comment ADD q7_reply_count INT64 DEFAULT 0;
MATCH (message:Post)
WITH message, count { MATCH (message)<-[:Person_likes_Post]-(:Person) } AS likeCount
SET message.q7_like_cnt = likeCount;

MATCH (message:Post)
WITH message, count { MATCH (message)<-[:Comment_replyOf_Post]-(:Comment) } AS replyCount
SET message.q7_reply_count = replyCount;

MATCH (message:Comment)
WITH message, count { MATCH (message)<-[:Person_likes_Comment]-(:Person) } AS likeCount
SET message.q7_like_cnt = likeCount;

MATCH (message:Comment)
WITH message, count { MATCH (message)<-[:Comment_replyOf_Comment]-(:Comment) } AS replyCount
SET message.q7_reply_count = replyCount;
