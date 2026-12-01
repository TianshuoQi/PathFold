ALTER TABLE Symptom ADD IF NOT EXISTS het_treats_ctd_presents_dps_from_compound_count INT64 DEFAULT 0;
FILL Symptom(het_treats_ctd_presents_dps_from_compound_count) FROM (
  MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)-[:PRESENTS_DpS]-(s:Symptom)
  RETURN s.id, count(*) AS het_treats_ctd_presents_dps_from_compound_count
);
