// Shared longest proper prefix: UPREGULATES_CuG.
MATCH (g:Gene)
REMOVE g.het_upregulates_cug_from_compound_count;
MATCH (c:Compound)-[:UPREGULATES_CuG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_upregulates_cug_from_compound_count = prefixCount;
