ALTER TABLE Anatomy ADD IF NOT EXISTS het_binds_cbg_expresses_aeg_from_compound_count INT64 DEFAULT 0;
FILL Anatomy(het_binds_cbg_expresses_aeg_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)-[:EXPRESSES_AeG]-(a:Anatomy)
  RETURN a.id, count(*) AS het_binds_cbg_expresses_aeg_from_compound_count
);
