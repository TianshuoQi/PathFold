// A6: A on PartSupp, per parameter — filled by q20/parameter.cypher
ALTER TABLE PartSupp ADD IF NOT EXISTS tpchShipQty DOUBLE DEFAULT 0.0;
