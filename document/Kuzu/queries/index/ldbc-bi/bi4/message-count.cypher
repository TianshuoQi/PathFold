// BI4 message index: for each forum and person, the number of messages by the
// person whose root post lies in the forum. Built over ROOT_POST (bi4/index.cypher).
DROP TABLE IF EXISTS BI4_MESSAGE_COUNT;
CREATE REL TABLE BI4_MESSAGE_COUNT(FROM FORUM TO PERSON, messageCount INT64);

MATCH (forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:ROOT_POST]-(message:POST:COMMENT)-[:HASCREATOR]->(person:PERSON)
WITH forum, person, count(*) AS messageCount
CREATE (forum)-[:BI4_MESSAGE_COUNT {messageCount: messageCount}]->(person);
