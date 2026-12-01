FILL {}() FROM (
  MATCH (allMessage:COMMENT:POST)
  WHERE allMessage.creationDate < TIMESTAMP('{}')
  WITH count(allMessage) AS totalMessageCount
  MATCH (message:COMMENT:POST)
  WHERE message.creationDate < TIMESTAMP('{}')
    AND message.content IS NOT NULL
  WITH
    totalMessageCount,
    date_part('year', message.creationDate) AS year,
    CASE WHEN label(message) = 'COMMENT' THEN true ELSE false END AS isComment,
    CASE
      WHEN message.length <  40 THEN 0
      WHEN message.length <  80 THEN 1
      WHEN message.length < 160 THEN 2
      ELSE                           3
    END AS lengthCategory,
    count(message) AS messageCount,
    sum(message.length) AS sumMessageLength,
    min(message.id) AS representativeId
  MATCH (representative:COMMENT:POST {id: representativeId})-[:HASCREATOR]->(creator:PERSON)
  RETURN
    representative.id,
    creator.id,
    year,
    isComment,
    lengthCategory,
    messageCount,
    sumMessageLength,
    totalMessageCount
);
