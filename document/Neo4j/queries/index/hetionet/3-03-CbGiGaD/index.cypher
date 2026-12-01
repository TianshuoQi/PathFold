// Shared longest proper prefix: BINDS_CbG -> INTERACTS_GiG.
MATCH (g2:Gene)
REMOVE g2.het_binds_cbg_interacts_gig_from_compound_count;
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:INTERACTS_GiG]-(g2:Gene)
WITH g2, count(*) AS prefixCount
SET g2.het_binds_cbg_interacts_gig_from_compound_count = prefixCount;
