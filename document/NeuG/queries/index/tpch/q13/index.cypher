// A3: A on Customer, per parameter — filled by q13/parameter.cypher
ALTER TABLE Customer ADD IF NOT EXISTS tpchOrderCntFiltered INT64 DEFAULT 0;
