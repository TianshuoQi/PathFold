MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
WHERE p.name STARTS WITH $color AND n.name = $nation
WITH DISTINCT ps
MATCH (ps)<-[:L_PS]-(l:Lineitem)
WHERE l.shipdate >= CAST($date AS DATE) AND l.shipdate < CAST($dateEnd AS DATE)
WITH ps, sum(l.quantity) AS qty
WITH ps, qty
WHERE ps.availqty > 0.5 * qty
MATCH (ps)-[:PS_SUPP]->(s:Supplier)
RETURN DISTINCT s.name AS s_name, s.address AS s_address
ORDER BY s_name
