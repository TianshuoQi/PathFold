// Shared longest proper prefix: TREATS_CtD.
MATCH (d1:Disease)
REMOVE d1.het_treats_ctd_from_compound_count;
MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
WITH d1, count(*) AS prefixCount
SET d1.het_treats_ctd_from_compound_count = prefixCount;
