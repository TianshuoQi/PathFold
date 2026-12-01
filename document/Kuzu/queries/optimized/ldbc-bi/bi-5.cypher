MATCH (message:COMMENT:POST)-[cico_r1:HASTAG]->(tag:TAG), (message)-[cico_r2:HASCREATOR]->(person:PERSON) WHERE (tag.name = $tag) WITH person, message, sum(message.likeCount) AS likeCount WITH person, message, likeCount, sum(message.replyCount) AS replyCount WITH person, count(message) AS messageCount, sum(likeCount) AS likeCount, sum(replyCount) AS replyCount RETURN
  person.id AS personId,
  replyCount,
  likeCount,
  messageCount,
  messageCount + 2 * replyCount + 10 * likeCount AS score
ORDER BY score DESC, personId ASC
LIMIT 100;
