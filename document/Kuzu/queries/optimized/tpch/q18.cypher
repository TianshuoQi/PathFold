MATCH (o:Orders) WHERE (o.__neug_fill_state_n_rows_9b44c2c5c5b7eda1 > 0) WITH o, o.tpchQtySum AS total_qty WITH o, total_qty
WHERE total_qty > CAST($quantity AS DOUBLE) MATCH (c:Customer)<-[:O_CUST]-(o)
RETURN c.name AS c_name, c.id AS c_custkey, o.id AS o_orderkey,
       o.orderdate AS o_orderdate, o.totalprice AS o_totalprice,
       total_qty AS sum_qty
ORDER BY o_totalprice DESC, o_orderdate
LIMIT 100
