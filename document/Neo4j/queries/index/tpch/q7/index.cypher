MATCH (o:Orders)-[:O_CUST]->(:Customer)-[:C_NATION]->(n:Nation)
WITH o, n.name AS value0
SET o.tpchCustNation = value0
RETURN count(*);
