ALTER TABLE Gene ADD IF NOT EXISTS het_upregulates_cug_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:UPREGULATES_CuG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_upregulates_cug_from_compound_count = prefixCount;
