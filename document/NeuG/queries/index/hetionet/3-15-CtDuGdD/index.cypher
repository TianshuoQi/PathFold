ALTER TABLE Gene ADD IF NOT EXISTS het_treats_ctd_upregulates_dug_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_treats_ctd_upregulates_dug_from_compound_count) FROM (
  MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)-[:UPREGULATES_DuG]-(g:Gene)
  RETURN g.id, count(*) AS het_treats_ctd_upregulates_dug_from_compound_count
);
