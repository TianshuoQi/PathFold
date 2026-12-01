// A11: A on Supplier, per parameter — filled by q15/parameter.cypher
ALTER TABLE Supplier ADD IF NOT EXISTS tpchQuarterRev DOUBLE DEFAULT 0.0;
