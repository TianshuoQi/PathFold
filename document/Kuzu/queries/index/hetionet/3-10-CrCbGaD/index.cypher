ALTER TABLE Gene ADD IF NOT EXISTS het_resembles_crc_binds_cbg_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2:Compound)-[:BINDS_CbG]-(g:Gene)
WITH g, count(*) AS prefixCount
SET g.het_resembles_crc_binds_cbg_from_compound_count = prefixCount;
