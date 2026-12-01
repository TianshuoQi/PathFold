ALTER TABLE Compound ADD IF NOT EXISTS het_includes_pcic_includes_pcic_from_compound_count INT64 DEFAULT 0;

MATCH (c1:Compound)-[:INCLUDES_PCiC]-(pc:PharmacologicClass)
MATCH (pc:PharmacologicClass)-[:INCLUDES_PCiC]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_includes_pcic_includes_pcic_from_compound_count = prefixCount;
