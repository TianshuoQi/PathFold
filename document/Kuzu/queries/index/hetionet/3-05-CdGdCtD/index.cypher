ALTER TABLE Compound ADD IF NOT EXISTS het_downregulates_cdg_downregulates_cdg_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_downregulates_cdg_downregulates_cdg_from_compound_count = prefixCount;
