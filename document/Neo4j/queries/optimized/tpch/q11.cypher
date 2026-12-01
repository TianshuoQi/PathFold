MATCH (n:Nation) WHERE ((n.name = $nation) AND (n.__neug_fill_state_n_rows_e9cd5ae672331f44 > 0)) WITH CASE WHEN (n.tpchStockValue IS NOT NULL) THEN n.tpchStockValue ELSE toFloat(0) END AS stock WITH sum(stock) * $fraction AS threshold MATCH (p:Part)<-[:PS_PART]-(ps2:PartSupp)-[:PS_SUPP]->(s2:Supplier)-[:S_NATION]->(n2:Nation)
WHERE n2.name = $nation
WITH p, threshold, sum(ps2.supplycost * ps2.availqty) AS value
WHERE value > threshold RETURN p.id AS ps_partkey, value
ORDER BY value DESC
