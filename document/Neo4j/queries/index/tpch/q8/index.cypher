MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(:Nation)-[:N_REGION]->(r:Region)
WITH o, r.name AS value0
SET o.tpchCustRegion = value0
RETURN count(*);
