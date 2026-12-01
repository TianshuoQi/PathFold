// Shared longest proper prefix: UPREGULATES_CuG -> UPREGULATES_CuG.
MATCH (c2:Compound)
REMOVE c2.het_upregulates_cug_upregulates_cug_from_compound_count;
MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g:Gene)-[:UPREGULATES_CuG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_upregulates_cug_upregulates_cug_from_compound_count = prefixCount;
