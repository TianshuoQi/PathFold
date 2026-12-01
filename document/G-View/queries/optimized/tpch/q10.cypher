UNWIND $VQ10 AS row
MATCH (o:Orders) WHERE id(o) = row[0]
  AND o.orderdate >= date($date) AND o.orderdate < date($dateEnd)
WITH o, row[1] AS order_revenue
MATCH (c:Customer)<-[:O_CUST]-(o)
WITH c, sum(order_revenue) AS revenue
MATCH (c)-[:C_NATION]->(n:Nation)
RETURN c.id AS c_custkey, c.name AS c_name, revenue,
       c.acctbal AS c_acctbal, n.name AS n_name, c.address AS c_address,
       c.phone AS c_phone, c.comment AS c_comment
ORDER BY revenue DESC
LIMIT 20
