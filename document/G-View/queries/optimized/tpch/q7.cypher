MATCH (na:Nation {name: $nation1}), (nb:Nation {name: $nation2})
UNWIND $VQ7 AS row
WITH na, nb, row WHERE row[1] = id(na) OR row[1] = id(nb)
MATCH (o:Orders) WHERE id(o) = row[0]
MATCH (n1:Nation)<-[:S_NATION]-(s:Supplier)<-[:L_SUPP]-(l:Lineitem)-[:L_ORDER]->(o)
WHERE ((n1 = na AND row[1] = id(nb)) OR (n1 = nb AND row[1] = id(na)))
  AND l.shipdate >= date('1995-01-01') AND l.shipdate <= date('1996-12-31')
WITH n1.name AS supp_nation, CASE WHEN row[1] = id(na) THEN na.name ELSE nb.name END AS cust_nation,
     CASE WHEN l.shipdate < date('1996-01-01') THEN 1995 ELSE 1996 END AS l_year,
     l.extendedprice * (1.0 - l.discount) AS volume
RETURN supp_nation, cust_nation, l_year, sum(volume) AS revenue
ORDER BY supp_nation, cust_nation, l_year
