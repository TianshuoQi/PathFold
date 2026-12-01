// Shared longest proper prefix: BINDS_CbG -> PARTICIPATES_GpBP.
MATCH (bp:BiologicalProcess)
REMOVE bp.het_binds_cbg_participates_gpbp_from_compound_count;
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess)
WITH bp, count(*) AS prefixCount
SET bp.het_binds_cbg_participates_gpbp_from_compound_count = prefixCount;
