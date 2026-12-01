// Shared longest proper prefix: PALLIATES_CpD -> PALLIATES_CpD.
MATCH (c2:Compound)
REMOVE c2.het_palliates_cpd_palliates_cpd_from_compound_count;
MATCH (c1:Compound)-[:PALLIATES_CpD]-(d1:Disease)
MATCH (d1:Disease)-[:PALLIATES_CpD]-(c2:Compound)
WITH c2, count(*) AS prefixCount
SET c2.het_palliates_cpd_palliates_cpd_from_compound_count = prefixCount;
