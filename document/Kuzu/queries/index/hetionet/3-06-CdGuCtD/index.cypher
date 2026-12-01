ALTER TABLE Compound ADD IF NOT EXISTS het_downregulates_cdg_upregulates_cug_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g:Gene)-[:UPREGULATES_CuG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_downregulates_cdg_upregulates_cug_from_compound_count = prefixCount;
