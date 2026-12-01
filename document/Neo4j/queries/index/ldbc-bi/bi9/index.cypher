// Materialize each message's root post for BI9.
MATCH ()-[rel:ROOT_POST]->()
CALL (rel) {
  DELETE rel
} IN TRANSACTIONS OF 10000 ROWS;
MATCH (post:Post)
CALL (post) {
  MERGE (post)-[:ROOT_POST]->(post)
} IN TRANSACTIONS OF 10000 ROWS;
MATCH (comment:Comment)
CALL (comment) {
  MATCH (comment)-[:REPLY_OF*1..]->(post:Post)
  WITH DISTINCT comment, post
  MERGE (comment)-[:ROOT_POST]->(post)
} IN TRANSACTIONS OF 10000 ROWS;
