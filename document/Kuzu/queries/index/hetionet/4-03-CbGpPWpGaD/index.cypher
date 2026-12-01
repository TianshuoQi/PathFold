ALTER TABLE Pathway ADD IF NOT EXISTS het_binds_cbg_participates_gppw_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1:Gene)-[:PARTICIPATES_GpPW]-(pw:Pathway)
WITH pw, count(*) AS prefixCount
SET pw.het_binds_cbg_participates_gppw_from_compound_count = prefixCount;
