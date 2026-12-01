// Shared longest proper prefix: INCLUDES_PCiC -> INCLUDES_PCiC.
MATCH (c2:Compound)
REMOVE c2.het_includes_pcic_includes_pcic_from_compound_count;
MATCH (c1:Compound)-[:INCLUDES_PCiC]-(pc:PharmacologicClass)
MATCH (pc:PharmacologicClass)-[:INCLUDES_PCiC]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_includes_pcic_includes_pcic_from_compound_count = prefixCount;
