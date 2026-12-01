COPY (
  MATCH (post:Post)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST)
  RETURN
    message.id AS messageId,
    post.id AS postId,
    length(e) AS replyOfLength
  ORDER BY
    replyOfLength ASC,
    messageId ASC,
    postId ASC
) TO '__OUTPUT_CSV__' (HEADER = true, DELIMITER = ',');
