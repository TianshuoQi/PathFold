MATCH (message:COMMENT:POST)
WHERE message.creationDate < TIMESTAMP('{}')
WITH count(message) AS totalMessageCount
MATCH (message:COMMENT:POST)
WHERE message.creationDate < TIMESTAMP('{}')
  AND message.content IS NOT NULL
  AND message.content <> ''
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
  sum(message.length) AS sumMessageLength
RETURN
  year,
  isComment,
  lengthCategory,
  messageCount,
  1.0 * sumMessageLength / messageCount AS averageMessageLength,
  sumMessageLength,
  1.0 * messageCount / totalMessageCount AS percentageOfMessages
ORDER BY
  year DESC,
  isComment ASC,
  lengthCategory ASC;
