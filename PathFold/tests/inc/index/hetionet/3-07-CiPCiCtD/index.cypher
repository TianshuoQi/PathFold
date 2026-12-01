ALTER TABLE Compound ADD IF NOT EXISTS het_includes_pcic_includes_pcic_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_includes_pcic_includes_pcic_from_compound_count) FROM (
  MATCH (c1:Compound)-[:INCLUDES_PCiC]-(pc:PharmacologicClass)-[:INCLUDES_PCiC]-(c2:Compound)
  RETURN c2.id, count(*) AS het_includes_pcic_includes_pcic_from_compound_count
);
