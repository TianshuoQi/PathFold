// BI20: Neo4j range index over KNOWS.bi20StudyPairCount (written by bi20/index.cypher).
// The GDS projection in the optimized query keeps only KNOWS edges with a shared
// university (bi20StudyPairCount > 0), and this index lets Neo4j read those edges
// instead of scanning every KNOWS. It is engine-side access support for the
// CICO-built column, not a new materialization.
CREATE RANGE INDEX knows_bi20_study_pair_count IF NOT EXISTS FOR ()-[k:KNOWS]-() ON (k.bi20StudyPairCount);
CALL db.awaitIndexes(600);
