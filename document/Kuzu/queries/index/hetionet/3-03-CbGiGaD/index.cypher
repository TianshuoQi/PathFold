ALTER TABLE Gene ADD IF NOT EXISTS het_binds_cbg_interacts_gig_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:INTERACTS_GiG]-(g2:Gene)
WITH g2, count(*) AS prefixCount
SET g2.het_binds_cbg_interacts_gig_from_compound_count = prefixCount;
