ALTER TABLE SideEffect ADD IF NOT EXISTS het_causes_ccse_from_compound_count INT64 DEFAULT 0;
FILL SideEffect(het_causes_ccse_from_compound_count) FROM (
  MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect)
  RETURN se.id, count(*) AS het_causes_ccse_from_compound_count
);
