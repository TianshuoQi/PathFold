ALTER TABLE Gene ADD IF NOT EXISTS het_binds_cbg_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_binds_cbg_from_compound_count = prefixCount;
