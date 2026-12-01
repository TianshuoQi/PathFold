ALTER TABLE Gene ADD IF NOT EXISTS het_downregulates_cdg_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_downregulates_cdg_from_compound_count) FROM (
  MATCH (c:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
  RETURN g.id, count(*) AS het_downregulates_cdg_from_compound_count
);
