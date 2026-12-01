// BI6 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi6/index.cypher
// PHASE: static: Person likeCount for all Person, once
// SHA256: 42ae776021ed3cdf9c1deb529a2b2a15c0a0cfe422f4013d4a1066407ae3810e
// Source-aligned with Kuzu queries/index/ldbc-bi/bi6/index.cypher.
MATCH (person:Person) REMOVE person.likeCount;
MATCH (person2:Person)
WITH person2,
     count {
       MATCH (person2)<-[:HAS_CREATOR]-(:Message)<-[:LIKES]-(:Person)
     } AS likeCount
SET person2.likeCount = likeCount;
