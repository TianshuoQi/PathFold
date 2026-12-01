MATCH (r:Region)<-[:N_REGION]-(n:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o:Orders)
WHERE r.name = $region AND o.orderdate >= CAST($date AS DATE) AND o.orderdate < CAST($dateEnd AS DATE)
WITH DISTINCT o, n.name AS n_name, n MATCH (o)-[TPCH_Q5_LOCAL_REV:TPCH_Q5_LOCAL_REV]->(n) WITH o, n_name, sum(TPCH_Q5_LOCAL_REV.revenue) AS local_revenue RETURN n_name, sum(local_revenue) AS revenue
ORDER BY revenue DESC
