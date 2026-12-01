// Shared longest proper prefix: BINDS_CbG -> EXPRESSES_AeG.
MATCH (a:Anatomy)
REMOVE a.het_binds_cbg_expresses_aeg_from_compound_count;
MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g:Gene)-[:EXPRESSES_AeG]-(a:Anatomy)
WITH a, count(*) AS prefixCount
SET a.het_binds_cbg_expresses_aeg_from_compound_count = prefixCount;
