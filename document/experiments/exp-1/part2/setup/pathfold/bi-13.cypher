// BI13 PathFold: rebuild every Person message count for each $endDate before timing.
// SOURCE: Neo4j/queries/index/ldbc-bi/bi13/parameter.cypher
// Country, location paths and Person creation date are evaluated online.
// The index depends only on endDate and includes Persons with zero messages.
MATCH (person:Person)
OPTIONAL MATCH (person)<-[:HAS_CREATOR]-(message:Message)
WHERE message.creationDate < $endDate
WITH person, count(message) AS messageCount
SET person.bi13MessageCount = messageCount;
