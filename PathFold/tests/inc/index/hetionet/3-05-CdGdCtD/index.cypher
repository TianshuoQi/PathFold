ALTER TABLE Compound ADD IF NOT EXISTS het_downregulates_cdg_downregulates_cdg_from_compound_count INT64 DEFAULT 0;
FILL Compound(het_downregulates_cdg_downregulates_cdg_from_compound_count) FROM (
  MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)-[:DOWNREGULATES_CdG]-(c2:Compound)
  RETURN c2.id, count(*) AS het_downregulates_cdg_downregulates_cdg_from_compound_count
);
