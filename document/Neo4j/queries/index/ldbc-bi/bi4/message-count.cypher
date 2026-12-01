// BI4 message index: for each forum and person, the number of messages by the
// person whose root post lies in the forum. Built over ROOT_POST (bi4/index.cypher).
CYPHER runtime=slotted
MATCH ()-[rel:BI4_MESSAGE_COUNT]->()
CALL (rel) {
  DELETE rel
} IN TRANSACTIONS OF 10000 ROWS;

CYPHER runtime=slotted
MATCH (forum:Forum)
CALL (forum) {
  MATCH (forum)-[:CONTAINER_OF]->(:Post)<-[:ROOT_POST]-(message:Message)-[:HAS_CREATOR]->(person:Person)
  WITH forum, person, count(*) AS messageCount
  CREATE (forum)-[:BI4_MESSAGE_COUNT {messageCount: messageCount}]->(person)
} IN TRANSACTIONS OF 1000 ROWS;
