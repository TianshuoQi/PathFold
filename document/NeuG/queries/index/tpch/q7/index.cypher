// IO2: P on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchCustNation STRING DEFAULT '';
FILL Orders(tpchCustNation) FROM (
  MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(n:Nation)
  RETURN o.id, n.name
);
