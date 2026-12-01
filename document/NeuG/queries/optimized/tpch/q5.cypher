MATCH (r:Region)<-[:N_REGION]-(n:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o:Orders)
WHERE r.name = $region AND o.orderdate >= CAST($date AS DATE) AND o.orderdate < CAST($dateEnd AS DATE)
WITH DISTINCT o, n
MATCH (o)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(n)
RETURN n.name AS n_name, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
ORDER BY revenue DESC
