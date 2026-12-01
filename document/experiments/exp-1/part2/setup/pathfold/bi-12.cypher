// BI12 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi12/parameter.cypher
// PHASE: parameter: Person.bi12MessageCount for each parameter group (Exp-1 index)
// SHA256: 863e3daa4ae512614bdcb7dffd9b64ccdddebd61c0a342ffb218e65cc23fb690
// Count source paths for this date, length threshold and language list.
MATCH (person:Person) SET person.bi12MessageCount = 0;
MATCH (person:Person)<-[:HAS_CREATOR]-(message:Message)-[:REPLY_OF*0..]->(post:Post)
WHERE message.content IS NOT NULL AND message.length < $lengthThreshold
  AND message.creationDate > $startDate AND post.language IN $languages
WITH person, count(message) AS messageCount
SET person.bi12MessageCount = messageCount;
