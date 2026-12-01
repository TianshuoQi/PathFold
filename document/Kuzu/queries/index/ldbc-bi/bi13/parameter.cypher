// Country, location paths and Person creation date are evaluated online.
// The index depends only on endDate and includes Persons with zero messages.
MATCH (person:PERSON)
OPTIONAL MATCH (person)<-[:HASCREATOR]-(message:POST:COMMENT)
WHERE CAST(message.creationDate AS TIMESTAMP) < CAST($endDate AS TIMESTAMP)
WITH person, count(message) AS messageCount
SET person.bi13MessageCount = messageCount;
