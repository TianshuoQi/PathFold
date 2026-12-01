ALTER TABLE Compound ADD IF NOT EXISTS het_resembles_crc_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_resembles_crc_from_compound_count = prefixCount;
