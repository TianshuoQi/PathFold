// Shared longest proper prefix: RESEMBLES_CrC.
MATCH (c2:Compound)
REMOVE c2.het_resembles_crc_from_compound_count;
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_resembles_crc_from_compound_count = prefixCount;
