// BI3 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi3/index.cypher
// PHASE: static: ROOT_POST, shared with BI9/BI12/BI17, once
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

// SOURCE: Neo4j/queries/index/ldbc-bi/bi11/index.cypher
// PHASE: static: BI11_PERSON_COUNTRY, shared with BI11, once
// SHA256: b4fb77930963c7da1041b51101c3bcbc440fdecb4bcfc19aaa33e331dc50a609
// BI11 materializes Person -> City -> Country as a Person -> Country edge.
// Rebuild derived edges so rerunning setup also removes stale memberships.
MATCH (:Person)-[membership:BI11_PERSON_COUNTRY]->(:Country)
DELETE membership;

// DISTINCT preserves country membership without multiplying duplicate paths.
MATCH (person:Person)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country:Country)
WITH DISTINCT person, country
MERGE (person)-[:BI11_PERSON_COUNTRY]->(country);
