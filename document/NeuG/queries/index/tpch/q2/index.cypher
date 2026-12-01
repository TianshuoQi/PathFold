// IS2: P on Supplier
ALTER TABLE Supplier ADD IF NOT EXISTS tpchNationR STRING DEFAULT '';
ALTER TABLE Supplier ADD IF NOT EXISTS tpchRegion STRING DEFAULT '';
FILL Supplier(tpchNationR, tpchRegion) FROM (
  MATCH (s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region)
  RETURN s.id, n.name, r.name
);
