ALTER TABLE Gene ADD IF NOT EXISTS het_downregulates_cdg_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_downregulates_cdg_from_compound_count = prefixCount;
