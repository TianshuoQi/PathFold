MATCH (n1:Nation)<-[:S_NATION]-(s:Supplier)<-[:L_SUPP]-(l:Lineitem)-[:L_ORDER]->(o:Orders)-[:O_CUST]->(c:Customer)-[:C_NATION]->(n2:Nation)
WHERE ((n1.name = $nation1 AND n2.name = $nation2) OR (n1.name = $nation2 AND n2.name = $nation1))
  AND l.shipdate >= CAST('1995-01-01' AS DATE) AND l.shipdate <= CAST('1996-12-31' AS DATE)
WITH n1.name AS supp_nation, n2.name AS cust_nation,
     CASE WHEN l.shipdate < CAST('1996-01-01' AS DATE) THEN 1995 ELSE 1996 END AS l_year,
     l.extendedprice * (1.0 - l.discount) AS volume
RETURN supp_nation, cust_nation, l_year, sum(volume) AS revenue
ORDER BY supp_nation, cust_nation, l_year
