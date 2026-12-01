ALTER TABLE Disease ADD IF NOT EXISTS het_treats_ctd_from_compound_count INT64 DEFAULT 0;
FILL Disease(het_treats_ctd_from_compound_count) FROM (
  MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
  RETURN d1.id, count(*) AS het_treats_ctd_from_compound_count
);
