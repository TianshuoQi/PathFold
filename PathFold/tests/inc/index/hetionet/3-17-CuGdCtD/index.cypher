ALTER TABLE Compound ADD IF NOT EXISTS het_upregulates_cug_downregulates_cdg_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_upregulates_cug_downregulates_cdg_from_compound_count) FROM (
  MATCH (c1:Compound)-[:UPREGULATES_CuG]-(g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
  RETURN c2.id, count(*) AS het_upregulates_cug_downregulates_cdg_from_compound_count
);
