ALTER TABLE Anatomy ADD IF NOT EXISTS het_binds_cbg_expresses_aeg_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g:Gene)-[:EXPRESSES_AeG]-(a:Anatomy)
WITH a, count(*) AS prefixCount
SET a.het_binds_cbg_expresses_aeg_from_compound_count = prefixCount;
