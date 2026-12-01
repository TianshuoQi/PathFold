MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
WHERE p.name STARTS WITH $color AND n.name = $nation
WITH DISTINCT ps MATCH (ps) WHERE (ps.__neug_fill_state_n_rows_a87b8d568315629a > 0) WITH ps, CASE WHEN (max(ps.tpchShipQty) IS NOT NULL) THEN max(ps.tpchShipQty) ELSE toFloat(0) END AS qty WITH ps, qty
WHERE ps.availqty > 0.5 * qty MATCH (ps)-[:PS_SUPP]->(s:Supplier)
RETURN DISTINCT s.name AS s_name, s.address AS s_address
ORDER BY s_name
