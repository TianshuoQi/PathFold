// Shared longest proper prefix: BINDS_CbG -> PARTICIPATES_GpPW.
MATCH (pw:Pathway)
REMOVE pw.het_binds_cbg_participates_gppw_from_compound_count;
MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:PARTICIPATES_GpPW]-(pw:Pathway)
WITH pw, count(*) AS prefixCount
SET pw.het_binds_cbg_participates_gppw_from_compound_count = prefixCount;
