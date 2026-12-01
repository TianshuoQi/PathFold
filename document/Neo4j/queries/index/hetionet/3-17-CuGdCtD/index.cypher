// Shared longest proper prefix: UPREGULATES_CuG -> DOWNREGULATES_CdG.
MATCH (c2:Compound)
REMOVE c2.het_upregulates_cug_downregulates_cdg_from_compound_count;
MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_upregulates_cug_downregulates_cdg_from_compound_count = prefixCount;
