MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)
WHERE o.orderdate >= CAST($date AS DATE) AND o.orderdate < CAST($dateEnd AS DATE) AND l.returnflag = 'R'
WITH o, sum(l.extendedprice * (1.0 - l.discount)) AS order_revenue
MATCH (c:Customer)<-[:O_CUST]-(o)
WITH c, sum(order_revenue) AS revenue
MATCH (c)-[:C_NATION]->(n:Nation)
RETURN c.id AS c_custkey, c.name AS c_name, revenue,
       c.acctbal AS c_acctbal, n.name AS n_name, c.address AS c_address,
       c.phone AS c_phone, c.comment AS c_comment
ORDER BY revenue DESC
LIMIT 20
