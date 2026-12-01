// BI17 reads ROOT_FORUM: one edge from each message to the forum of its root
// post (ROOT_POST, built by bi3, followed by CONTAINER_OF).
CYPHER runtime=slotted
MATCH ()-[rel:ROOT_FORUM]->()
CALL (rel) {
  DELETE rel
} IN TRANSACTIONS OF 10000 ROWS;

CYPHER runtime=slotted
MATCH (message:Message)
CALL (message) {
  MATCH (message)-[:ROOT_POST]->(:Post)<-[:CONTAINER_OF]-(forum:Forum)
  CREATE (message)-[:ROOT_FORUM]->(forum)
} IN TRANSACTIONS OF 10000 ROWS;
