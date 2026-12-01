ALTER TABLE Gene ADD IF NOT EXISTS het_treats_ctd_upregulates_dug_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1:Disease)-[:UPREGULATES_DuG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_treats_ctd_upregulates_dug_from_compound_count = prefixCount;
