// Shared longest proper prefix: DOWNREGULATES_CdG.
MATCH (g:Gene)
REMOVE g.het_downregulates_cdg_from_compound_count;
MATCH (c:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_downregulates_cdg_from_compound_count = prefixCount;
