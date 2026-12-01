ALTER TABLE Compound ADD IF NOT EXISTS het_palliates_cpd_palliates_cpd_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_palliates_cpd_palliates_cpd_from_compound_count) FROM (
  MATCH (c1:Compound)-[:PALLIATES_CpD]-(d1:Disease)-[:PALLIATES_CpD]-(c2:Compound)
  RETURN c2.id, count(*) AS het_palliates_cpd_palliates_cpd_from_compound_count
);
