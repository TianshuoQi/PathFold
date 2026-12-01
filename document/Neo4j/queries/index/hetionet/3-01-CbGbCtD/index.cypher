// Shared longest proper prefix: BINDS_CbG -> BINDS_CbG.
MATCH (c2:Compound)
REMOVE c2.het_binds_cbg_binds_cbg_from_compound_count;
MATCH (c1:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g:Gene)-[:BINDS_CbG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_binds_cbg_binds_cbg_from_compound_count = prefixCount;
