// Shared one-hop prefix: CAUSES_CcSE.
MATCH (se:SideEffect)
REMOVE se.het_causes_ccse_from_compound_count;
MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)
WITH se, count(*) AS prefixCount
SET se.het_causes_ccse_from_compound_count = prefixCount;
