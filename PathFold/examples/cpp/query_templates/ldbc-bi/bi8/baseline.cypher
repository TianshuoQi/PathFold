MATCH (tag:TAG {name: $tag})
MATCH (person:PERSON)
OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag)
WITH tag, person, count(DISTINCT interest) AS interestCount
WITH tag, person, 100 * interestCount AS interestScore
OPTIONAL MATCH (tag)<-[:HASTAG]-(message:COMMENT:POST)-[:HASCREATOR]->(person)
  WHERE $startDate < message.creationDate
    AND message.creationDate < $endDate
WITH tag, person, interestScore, count(DISTINCT message) AS messageCount
WITH tag, person, interestScore + messageCount AS score
WHERE score > 0
OPTIONAL MATCH (person)-[:KNOWS]-(friend:PERSON)
OPTIONAL MATCH (friend)-[friendInterest:HASINTEREST]->(tag)
WITH tag, person, score, friend, count(DISTINCT friendInterest) AS friendInterestCount
WITH tag, person, score, friend, 100 * friendInterestCount AS friendInterestScore
OPTIONAL MATCH (tag)<-[:HASTAG]-(friendMessage:COMMENT:POST)-[:HASCREATOR]->(friend)
  WHERE $startDate < friendMessage.creationDate
    AND friendMessage.creationDate < $endDate
WITH person, score, friend, friendInterestScore, count(DISTINCT friendMessage) AS friendMessageCount
WITH person, score, friend, friendInterestScore + friendMessageCount AS friendScore
RETURN
  person.id,
  score,
  sum(friendScore) AS friendsScore
ORDER BY
  score + friendsScore DESC,
  person.id ASC
LIMIT 100
