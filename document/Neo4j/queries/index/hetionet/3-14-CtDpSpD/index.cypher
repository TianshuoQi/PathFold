// Shared longest proper prefix: TREATS_CtD -> PRESENTS_DpS.
MATCH (s:Symptom)
REMOVE s.het_treats_ctd_presents_dps_from_compound_count;
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1:Disease)-[:PRESENTS_DpS]-(s:Symptom)
WITH s, count(*) AS prefixCount
SET s.het_treats_ctd_presents_dps_from_compound_count = prefixCount;
