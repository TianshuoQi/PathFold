// BI20 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi20/index.cypher
// PHASE: static: bi20_weight (Exp-1 index), once
// SHA256: 8f97123ff2a99f9e5eed63ddd326efd817c5ee5465ab6b9e1a14a4a6ec202b0f
// BI20 optimized materialization for Neo4j.
//
// Weight of a KNOWS pair is the smallest absolute class-year gap over every
// university both persons studied at, plus one. A pair without a shared
// university keeps no property, so the projected graph drops it just like
// The BI20 optimized graph projection requires this relationship weight.
MATCH (personA:Person)-[knows:KNOWS]->(personB:Person)
OPTIONAL MATCH (personA)-[saA:STUDY_AT]->(u:University)<-[saB:STUDY_AT]-(personB)
WITH knows, min(abs(saA.classYear - saB.classYear)) + 1 AS weight
SET knows.bi20_weight = weight
