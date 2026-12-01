MATCH (p:Part)
WHERE p.type = $type
WITH p
MATCH (p)<-[:L_PART]-(l:Lineitem)-[:L_SUPP]->(s:Supplier)-[:S_NATION]->(n2:Nation),
      (l)-[:L_ORDER]->(o:Orders)-[:O_CUST]->(c:Customer)-[:C_NATION]->(n1:Nation)-[:N_REGION]->(r:Region)
WHERE r.name = $region
  AND o.orderdate >= CAST('1995-01-01' AS DATE) AND o.orderdate <= CAST('1996-12-31' AS DATE)
WITH CASE WHEN o.orderdate < CAST('1996-01-01' AS DATE) THEN 1995 ELSE 1996 END AS o_year,
     l.extendedprice * (1.0 - l.discount) AS volume, n2.name AS nation
RETURN o_year,
       sum(CASE WHEN nation = $nation THEN volume ELSE 0.0 END) / sum(volume) AS mkt_share
ORDER BY o_year
