// Shared longest proper prefix: TREATS_CtD -> DOWNREGULATES_DdG.
MATCH (g:Gene)
REMOVE g.het_treats_ctd_downregulates_ddg_from_compound_count;
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1:Disease)-[:DOWNREGULATES_DdG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_treats_ctd_downregulates_ddg_from_compound_count = prefixCount;
