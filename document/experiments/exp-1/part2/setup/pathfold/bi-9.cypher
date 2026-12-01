// BI9 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi3/index.cypher
// PHASE: static: reuse ROOT_POST from BI3; build once for whole batch; bi9/index.cypher is NOT executed
// SHA256: 40b0b1ec04a5a3d225a728b99bf38405ef7b58bf26bba5c7ea287c8f5e6de865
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
  CREATE (message)-[:ROOT_POST]->(post)
} IN 16 CONCURRENT TRANSACTIONS OF 2000 ROWS;
