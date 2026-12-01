MATCH (r:Region)<-[:N_REGION]-(n:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o:Orders)
WHERE r.name = $region AND o.orderdate >= date($date) AND o.orderdate < date($dateEnd)
WITH DISTINCT o, n.name AS n_name MATCH (cico_n1:Customer)-[cico_r3:C_NATION]->(cico_n2:Nation) MATCH (o)-[cico_r4:O_CUST]->(cico_n1) MATCH (o)-[TPCH_Q5_LOCAL_REV:TPCH_Q5_LOCAL_REV]->(cico_n2) WITH o, n_name, sum(TPCH_Q5_LOCAL_REV.revenue) AS local_revenue RETURN n_name, sum(local_revenue) AS revenue
ORDER BY revenue DESC;
