// BI11 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi11/index.cypher
// PHASE: static: BI11_PERSON_COUNTRY, shared with BI3, once
// SHA256: b4fb77930963c7da1041b51101c3bcbc440fdecb4bcfc19aaa33e331dc50a609
// BI11 materializes Person -> City -> Country as a Person -> Country edge.
// Rebuild derived edges so rerunning setup also removes stale memberships.
MATCH (:Person)-[membership:BI11_PERSON_COUNTRY]->(:Country)
DELETE membership;

// DISTINCT preserves country membership without multiplying duplicate paths.
MATCH (person:Person)-[:IS_LOCATED_IN]->(:City)-[:IS_PART_OF]->(country:Country)
WITH DISTINCT person, country
MERGE (person)-[:BI11_PERSON_COUNTRY]->(country);
