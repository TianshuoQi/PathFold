// Shared longest proper prefix: RESEMBLES_CrC -> RESEMBLES_CrC.
MATCH (c3:Compound)
REMOVE c3.het_resembles_crc_resembles_crc_from_compound_count;
MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2:Compound)-[:RESEMBLES_CrC]-(c3:Compound)
WITH c3, count(*) AS prefixCount
SET c3.het_resembles_crc_resembles_crc_from_compound_count = prefixCount;
