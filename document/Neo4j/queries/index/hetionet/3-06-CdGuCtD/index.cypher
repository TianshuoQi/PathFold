// Shared longest proper prefix: DOWNREGULATES_CdG -> UPREGULATES_CuG.
MATCH (c2:Compound)
REMOVE c2.het_downregulates_cdg_upregulates_cug_from_compound_count;
MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g:Gene)-[:UPREGULATES_CuG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_downregulates_cdg_upregulates_cug_from_compound_count = prefixCount;
