ALTER TABLE Anatomy ADD IF NOT EXISTS het_treats_ctd_localizes_dla_from_compound_count INT64 DEFAULT 0;

MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1:Disease)-[:LOCALIZES_DlA]-(a:Anatomy)
WITH a, count(*) AS prefixCount
SET a.het_treats_ctd_localizes_dla_from_compound_count = prefixCount;
