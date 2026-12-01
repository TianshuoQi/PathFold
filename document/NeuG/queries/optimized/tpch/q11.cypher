MATCH (ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
WHERE n.name = $nation
WITH n, sum(ps.supplycost * ps.availqty) AS stock
WITH sum(stock) * $fraction AS threshold
MATCH (p:Part)<-[:PS_PART]-(ps2:PartSupp)-[:PS_SUPP]->(s2:Supplier)-[:S_NATION]->(n2:Nation)
WHERE n2.name = $nation
WITH p, threshold, sum(ps2.supplycost * ps2.availqty) AS value
WHERE value > threshold
RETURN p.id AS ps_partkey, value
ORDER BY value DESC
