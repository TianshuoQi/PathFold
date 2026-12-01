ALTER TABLE SideEffect ADD IF NOT EXISTS het_causes_ccse_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)
WITH se, count(*) AS prefixCount
SET se.het_causes_ccse_from_compound_count = prefixCount;
