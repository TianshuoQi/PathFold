// BI4 uses the shared ROOT_POST materialization for online message counts.
CYPHER runtime=slotted
MATCH ()-[rel:ROOT_POST]->()
CALL (rel) {
  DELETE rel
} IN 16 CONCURRENT TRANSACTIONS OF 2000 ROWS;

CYPHER runtime=slotted
MATCH (post:Post)
CALL (post) {
  CREATE (post)-[:ROOT_POST]->(post)
} IN 32 CONCURRENT TRANSACTIONS OF 5000 ROWS;

CYPHER runtime=slotted
MATCH (message:Comment)
CALL (message) {
  MATCH (message)-[:REPLY_OF*1..]->(post:Post)
  WITH DISTINCT message, post
  CREATE (message)-[:ROOT_POST]->(post)
} IN 16 CONCURRENT TRANSACTIONS OF 2000 ROWS;
