MATCH (r:Region {name: $region})<-[:N_REGION]-(rn:Nation)
WITH collect(id(rn)) AS nations
UNWIND $VQ5 AS row
WITH row WHERE row[1] IN nations
MATCH (o:Orders) WHERE id(o) = row[0]
  AND o.orderdate >= date($date) AND o.orderdate < date($dateEnd)
MATCH (n:Nation) WHERE id(n) = row[1]
  AND EXISTS { MATCH (n)<-[:C_NATION]-(:Customer)<-[:O_CUST]-(o) }
RETURN n.name AS n_name, sum(row[2]) AS revenue
ORDER BY revenue DESC
