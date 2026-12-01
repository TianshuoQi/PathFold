// Each message is counted once before the two OPTIONAL aggregates.
// Tag and creator edges remain online, preserving their multiplicity.
MATCH (message:Post:Comment)
OPTIONAL MATCH (message)<-[:Person_likes_Comment|:Person_likes_Post]-(liker:Person)
WITH message, count(liker) AS likeCount
OPTIONAL MATCH (message)<-[:Comment_replyOf_Comment|:Comment_replyOf_Post]-(comment:Comment)
WITH message, likeCount, count(comment) AS replyCount
MATCH (:Tag)<-[:Post_hasTag_Tag|:Comment_hasTag_Tag]-(message)-[:Post_hasCreator_Person|:Comment_hasCreator_Person]->(:Person)
RETURN sum(
  (CASE WHEN likeCount = 0 THEN 1 ELSE likeCount END) *
  (CASE WHEN replyCount = 0 THEN 1 ELSE replyCount END)
) AS count