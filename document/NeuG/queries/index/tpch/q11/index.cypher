// A7: A on Nation — stock value of all partsupps of the nation's suppliers
ALTER TABLE Nation ADD IF NOT EXISTS tpchStockValue DOUBLE DEFAULT 0.0;
FILL Nation(tpchStockValue) FROM (
  MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
  RETURN n.id, sum(ps.supplycost * ps.availqty)
);
