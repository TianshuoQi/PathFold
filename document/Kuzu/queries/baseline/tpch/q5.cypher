MATCH (r:Region)<-[:N_REGION]-(n:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o:Orders)
WHERE r.name = $region AND o.orderdate >= CAST($date AS DATE) AND o.orderdate < CAST($dateEnd AS DATE)
WITH DISTINCT o, n.name AS n_name
MATCH (o)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)-[:S_NATION]->(:Nation)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o)
WITH o, n_name, sum(l.extendedprice * (1.0 - l.discount)) AS local_revenue
RETURN n_name, sum(local_revenue) AS revenue
ORDER BY revenue DESC
