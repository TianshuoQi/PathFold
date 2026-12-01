ALTER TABLE Compound ADD IF NOT EXISTS het_downregulates_cdg_upregulates_cug_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_downregulates_cdg_upregulates_cug_from_compound_count) FROM (
  MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)-[:UPREGULATES_CuG]-(c2:Compound)
  RETURN c2.id, count(*) AS het_downregulates_cdg_upregulates_cug_from_compound_count
);
