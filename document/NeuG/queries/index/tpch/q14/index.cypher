// A10: A on Part, per parameter — filled by q14/parameter.cypher
ALTER TABLE Part ADD IF NOT EXISTS tpchMonthRev DOUBLE DEFAULT 0.0;
