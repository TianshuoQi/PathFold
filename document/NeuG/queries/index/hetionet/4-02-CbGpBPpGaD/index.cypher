ALTER TABLE BiologicalProcess ADD IF NOT EXISTS het_binds_cbg_participates_gpbp_from_compound_count INT64 DEFAULT 0;
FILL BiologicalProcess(het_binds_cbg_participates_gpbp_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess)
  RETURN bp.id, count(*) AS het_binds_cbg_participates_gpbp_from_compound_count
);
