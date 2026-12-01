ALTER TABLE Gene ADD IF NOT EXISTS het_upregulates_cug_from_compound_count INT64 DEFAULT 0;
FILL Gene(het_upregulates_cug_from_compound_count) FROM (
  MATCH (c:Compound)-[:UPREGULATES_CuG]-(g:Gene)
  RETURN g.id, count(*) AS het_upregulates_cug_from_compound_count
);
