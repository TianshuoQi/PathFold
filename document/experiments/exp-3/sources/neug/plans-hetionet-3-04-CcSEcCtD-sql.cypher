ALTER TABLE Compound ADD IF NOT EXISTS het_causes_ccse_causes_ccse_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_causes_ccse_causes_ccse_from_compound_count) FROM (
  MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)-[:CAUSES_CcSE]-(c2:Compound)
  RETURN c2.id, count(*) AS het_causes_ccse_causes_ccse_from_compound_count
);
