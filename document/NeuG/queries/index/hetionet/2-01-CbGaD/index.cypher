ALTER TABLE Gene ADD IF NOT EXISTS het_binds_cbg_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_binds_cbg_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
  RETURN g.id, count(*) AS het_binds_cbg_from_compound_count
);
