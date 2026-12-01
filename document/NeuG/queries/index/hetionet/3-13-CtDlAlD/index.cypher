ALTER TABLE Anatomy ADD IF NOT EXISTS het_treats_ctd_localizes_dla_from_compound_count INT64 DEFAULT 0;
FILL Anatomy(het_treats_ctd_localizes_dla_from_compound_count) FROM (
  MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)-[:LOCALIZES_DlA]-(a:Anatomy)
  RETURN a.id, count(*) AS het_treats_ctd_localizes_dla_from_compound_count
);
