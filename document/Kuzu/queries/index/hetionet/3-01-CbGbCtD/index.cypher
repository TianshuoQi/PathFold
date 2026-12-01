ALTER TABLE Compound ADD IF NOT EXISTS het_binds_cbg_binds_cbg_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g:Gene)-[:BINDS_CbG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_binds_cbg_binds_cbg_from_compound_count = prefixCount;
