ALTER TABLE Compound ADD IF NOT EXISTS het_upregulates_cug_downregulates_cdg_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_upregulates_cug_downregulates_cdg_from_compound_count = prefixCount;
