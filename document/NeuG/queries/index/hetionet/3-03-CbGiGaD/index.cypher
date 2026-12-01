ALTER TABLE Gene ADD IF NOT EXISTS het_binds_cbg_interacts_gig_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_binds_cbg_interacts_gig_from_compound_count) FROM (
  MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)-[:INTERACTS_GiG]-(g2:Gene)
  RETURN g2.id, count(*) AS het_binds_cbg_interacts_gig_from_compound_count
);
