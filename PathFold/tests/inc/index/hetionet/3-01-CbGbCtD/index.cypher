ALTER TABLE Compound ADD IF NOT EXISTS het_binds_cbg_binds_cbg_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_binds_cbg_binds_cbg_from_compound_count) FROM (
  MATCH (c1:Compound)-[:BINDS_CbG]-(g:Gene)-[:BINDS_CbG]-(c2:Compound)
  RETURN c2.id, count(*) AS het_binds_cbg_binds_cbg_from_compound_count
);
