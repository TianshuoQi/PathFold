ALTER TABLE Disease ADD IF NOT EXISTS het_treats_ctd_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
WITH d1, count(*) AS prefixCount
SET d1.het_treats_ctd_from_compound_count = prefixCount;
