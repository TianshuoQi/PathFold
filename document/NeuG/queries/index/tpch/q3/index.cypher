// A9: A on Orders, per parameter — filled by q3/parameter.cypher
ALTER TABLE Orders ADD IF NOT EXISTS tpchRevShippedAfter DOUBLE DEFAULT 0.0;
