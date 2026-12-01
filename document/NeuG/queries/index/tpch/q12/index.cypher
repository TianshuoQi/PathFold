// A12: A on Orders, per parameter — filled by q12/parameter.cypher (one column per ship mode)
ALTER TABLE Orders ADD IF NOT EXISTS tpchQ12Mode1 INT64 DEFAULT 0;
ALTER TABLE Orders ADD IF NOT EXISTS tpchQ12Mode2 INT64 DEFAULT 0;
