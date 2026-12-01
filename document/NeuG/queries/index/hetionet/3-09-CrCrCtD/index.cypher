ALTER TABLE Compound ADD IF NOT EXISTS het_resembles_crc_resembles_crc_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_resembles_crc_resembles_crc_from_compound_count) FROM (
  MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)-[:RESEMBLES_CrC]-(c3:Compound)
  RETURN c3.id, count(*) AS het_resembles_crc_resembles_crc_from_compound_count
);
