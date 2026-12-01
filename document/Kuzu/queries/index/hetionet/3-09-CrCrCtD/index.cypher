ALTER TABLE Compound ADD IF NOT EXISTS het_resembles_crc_resembles_crc_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2:Compound)-[:RESEMBLES_CrC]-(c3:Compound)
WITH c3, count(*) AS prefixCount
SET c3.het_resembles_crc_resembles_crc_from_compound_count = prefixCount;
