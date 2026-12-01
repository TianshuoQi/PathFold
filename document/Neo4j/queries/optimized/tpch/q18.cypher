MATCH (o:Orders)
WHERE o.tpchQtySum > toFloat($quantity)
WITH o, o.tpchQtySum AS total_qty
MATCH (c:Customer)<-[:O_CUST]-(o)
RETURN c.name AS c_name, c.id AS c_custkey, o.id AS o_orderkey,
       o.orderdate AS o_orderdate, o.totalprice AS o_totalprice,
       total_qty AS sum_qty
ORDER BY o_totalprice DESC, o_orderdate
LIMIT 100
