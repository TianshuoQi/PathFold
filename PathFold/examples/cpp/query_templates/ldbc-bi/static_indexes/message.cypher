FILL COMMENT(likeCount) FROM (MATCH (message:COMMENT)<-[:LIKES]-(liker:PERSON) RETURN message.id, count(liker));
FILL COMMENT(replyCount) FROM (MATCH (message:COMMENT)<-[:REPLYOF]-(reply:COMMENT) RETURN message.id, count(reply));
FILL POST(likeCount) FROM (MATCH (message:POST)<-[:LIKES]-(liker:PERSON) RETURN message.id, count(liker));
FILL POST(replyCount) FROM (MATCH (message:POST)<-[:REPLYOF]-(reply:COMMENT) RETURN message.id, count(reply));
