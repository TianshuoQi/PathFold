MATCH (s:Supplier)-[:S_NATION]->(n:Nation)-[:N_REGION]->(r:Region)
WITH s, n.name AS value0, r.name AS value1
SET s.tpchNationR = value0, s.tpchRegion = value1
RETURN count(*);
