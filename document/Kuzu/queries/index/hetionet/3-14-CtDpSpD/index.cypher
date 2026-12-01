ALTER TABLE Symptom ADD IF NOT EXISTS het_treats_ctd_presents_dps_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1:Disease)-[:PRESENTS_DpS]-(s:Symptom)
WITH s, count(*) AS prefixCount
SET s.het_treats_ctd_presents_dps_from_compound_count = prefixCount;
