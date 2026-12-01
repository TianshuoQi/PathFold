ALTER TABLE Gene ADD IF NOT EXISTS het_resembles_crc_binds_cbg_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_resembles_crc_binds_cbg_from_compound_count) FROM (
  MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)-[:BINDS_CbG]-(g:Gene)
  RETURN g.id, count(*) AS het_resembles_crc_binds_cbg_from_compound_count
);
