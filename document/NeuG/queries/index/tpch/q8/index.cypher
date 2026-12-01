// IO3: P on Orders
ALTER TABLE Orders ADD IF NOT EXISTS tpchCustRegion STRING DEFAULT '';
FILL Orders(tpchCustRegion) FROM (
  MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(:Nation)-[:N_REGION]->(r:Region)
  RETURN o.id, r.name
);
