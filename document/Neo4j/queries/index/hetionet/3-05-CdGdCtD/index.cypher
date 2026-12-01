// Shared longest proper prefix: DOWNREGULATES_CdG -> DOWNREGULATES_CdG.
MATCH (c2:Compound)
REMOVE c2.het_downregulates_cdg_downregulates_cdg_from_compound_count;
MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_downregulates_cdg_downregulates_cdg_from_compound_count = prefixCount;
