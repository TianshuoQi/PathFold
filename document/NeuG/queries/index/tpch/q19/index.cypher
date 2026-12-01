// A13: A on Part, per parameter — filled by q19/parameter.cypher (one column per OR branch)
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev1 DOUBLE DEFAULT 0.0;
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev2 DOUBLE DEFAULT 0.0;
ALTER TABLE Part ADD IF NOT EXISTS tpchQ19Rev3 DOUBLE DEFAULT 0.0;
