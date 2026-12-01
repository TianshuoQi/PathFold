MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)
WITH o, sum(l.quantity) AS total_qty
WITH o, total_qty
WHERE total_qty > CAST($quantity AS DOUBLE)
MATCH (c:Customer)<-[:O_CUST]-(o)
RETURN c.name AS c_name, c.id AS c_custkey, o.id AS o_orderkey,
       o.orderdate AS o_orderdate, o.totalprice AS o_totalprice,
       total_qty AS sum_qty
ORDER BY o_totalprice DESC, o_orderdate
LIMIT 100
