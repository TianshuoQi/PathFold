UNWIND $VQ3 AS row
WITH row WHERE row[1] > 0.0
MATCH (o:Orders) WHERE id(o) = row[0] AND o.orderdate < date($date)
MATCH (c:Customer)<-[:O_CUST]-(o)
WHERE c.mktsegment = $segment
WITH DISTINCT o, row[1] AS revenue
RETURN o.id AS l_orderkey, revenue, o.orderdate AS o_orderdate, o.shippriority AS o_shippriority
ORDER BY revenue DESC, o_orderdate
LIMIT 10
