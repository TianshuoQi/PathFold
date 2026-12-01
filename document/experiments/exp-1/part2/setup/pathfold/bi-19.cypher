// BI19 PathFold setup SQL used by SF1 validation.
// Sections reproduce the authoritative repository source verbatim.
// Shared static sections run once for the entire optimized BI library.
// Parameter sections run with each authoritative parameter group outside timing.
// Common imported indexes are in import-schema.cypher and exist on both sides.

// SOURCE: Neo4j/queries/index/ldbc-bi/bi19/index.cypher
// PHASE: static: weight_bi19 from the BI14 reply counts (Exp-1 index), once
// SHA256: 7310c29b7d36f0f6f9cacaf5087efca5bdc333b8751509e0624bfee259b178e6
// That file is no longer shipped: the current Neo4j BI19 query (CICO output) reads the
// BI14 counts directly. This section is the copy Exp-1 part 2 ran.
// BI19 shares the expensive directional reply counts built for BI14.
// Run bi14/index.cypher first. This pass only derives a constant-cost scalar
// from those counts; it does not rescan messages or cache path results.
// A pair with no reply witness is omitted by the GDS projection.
MATCH (:Person)-[knows:KNOWS]->(:Person)
WITH knows,
     coalesce(knows.bi14_case1_fwd, 0)
       + coalesce(knows.bi14_case1_rev, 0) AS numInteractions
SET knows.weight_bi19 = CASE
  WHEN numInteractions = 0 THEN null
  WHEN round(40 - sqrt(numInteractions)) > 1 THEN round(40 - sqrt(numInteractions))
  ELSE 1
END
