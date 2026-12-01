MATCH (c:Customer)<-[:O_CUST]-(o:Orders)
WHERE c.mktsegment = $segment AND o.orderdate < CAST($date AS DATE)
WITH DISTINCT o
MATCH (o)<-[:L_ORDER]-(l:Lineitem)
WHERE l.shipdate > CAST($date AS DATE)
WITH o, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
RETURN o.id AS l_orderkey, revenue, o.orderdate AS o_orderdate, o.shippriority AS o_shippriority
ORDER BY revenue DESC, o_orderdate
LIMIT 10
