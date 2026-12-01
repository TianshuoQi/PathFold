ALTER TABLE Pathway ADD IF NOT EXISTS het_binds_cbg_participates_gppw_from_compound_count INT64 DEFAULT 0;
FILL Pathway(het_binds_cbg_participates_gppw_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)-[:PARTICIPATES_GpPW]-(pw:Pathway)
  RETURN pw.id, count(*) AS het_binds_cbg_participates_gppw_from_compound_count
);
