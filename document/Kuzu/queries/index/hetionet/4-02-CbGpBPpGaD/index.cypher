ALTER TABLE BiologicalProcess ADD IF NOT EXISTS het_binds_cbg_participates_gpbp_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess)
WITH bp, count(*) AS prefixCount
SET bp.het_binds_cbg_participates_gpbp_from_compound_count = prefixCount;
