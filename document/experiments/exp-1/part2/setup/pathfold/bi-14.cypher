// BI14 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi14/index.cypher
// PHASE: static: four directional interaction counts on KNOWS, once
// SHA256: 98ea2cd06fd58598d676038e57a931135b7f79fc3aa50d347600ae2a717fb4ae
// Store the four BI14 interaction-case counts in both directions of each
// KNOWS relationship. Fwd means lower Person.id to higher Person.id. The timed
// query converts nonzero counts into the benchmark's 4/1/10/1 score.
MATCH ()-[knows:KNOWS]->()
REMOVE knows.bi14_score_fwd,
       knows.bi14_score_rev
SET knows.bi14_case1_fwd = 0,
    knows.bi14_case1_rev = 0,
    knows.bi14_case2_fwd = 0,
    knows.bi14_case2_rev = 0,
    knows.bi14_case3_fwd = 0,
    knows.bi14_case3_rev = 0,
    knows.bi14_case4_fwd = 0,
    knows.bi14_case4_rev = 0;

MATCH (from:Person)<-[:HAS_CREATOR]-(reply:Comment)-[:REPLY_OF]->
      (:Message)-[:HAS_CREATOR]->(to:Person)
WITH from, to, count(reply) AS interactionCount
MATCH (from)-[knows:KNOWS]-(to)
SET knows.bi14_case1_fwd =
      CASE WHEN from.id < to.id
        THEN interactionCount ELSE knows.bi14_case1_fwd END,
    knows.bi14_case1_rev =
      CASE WHEN from.id < to.id
        THEN knows.bi14_case1_rev ELSE interactionCount END,
    knows.bi14_case2_fwd =
      CASE WHEN from.id < to.id
        THEN knows.bi14_case2_fwd ELSE interactionCount END,
    knows.bi14_case2_rev =
      CASE WHEN from.id < to.id
        THEN interactionCount ELSE knows.bi14_case2_rev END;

MATCH (from:Person)-[:LIKES]->(message:Message)-[:HAS_CREATOR]->(to:Person)
WITH from, to, count(message) AS interactionCount
MATCH (from)-[knows:KNOWS]-(to)
SET knows.bi14_case3_fwd =
      CASE WHEN from.id < to.id
        THEN interactionCount ELSE knows.bi14_case3_fwd END,
    knows.bi14_case3_rev =
      CASE WHEN from.id < to.id
        THEN knows.bi14_case3_rev ELSE interactionCount END,
    knows.bi14_case4_fwd =
      CASE WHEN from.id < to.id
        THEN knows.bi14_case4_fwd ELSE interactionCount END,
    knows.bi14_case4_rev =
      CASE WHEN from.id < to.id
        THEN interactionCount ELSE knows.bi14_case4_rev END;
