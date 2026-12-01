ALTER TABLE Compound ADD IF NOT EXISTS het_resembles_crc_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_resembles_crc_from_compound_count) FROM (
  MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
  RETURN c2.id, count(*) AS het_resembles_crc_from_compound_count
);
