MATCH (p:Part)
WHERE p.type = $type
WITH p MATCH (l:Lineitem)-[cico_r1:L_ORDER]->(o:Orders), (l)-[cico_r2:L_PART]->(p), (l)-[cico_r3:L_SUPP]->(s:Supplier), (s)-[cico_r4:S_NATION]->(n2:Nation) WHERE (o.tpchCustRegion = $region) AND (o.orderdate >= CAST('1995-01-01'AS DATE)) AND (o.orderdate <= CAST('1996-12-31'AS DATE)) WITH CASE WHEN (o.orderdate < CAST('1996-01-01'AS DATE)) THEN 1995 ELSE 1996 END AS o_year, (l.extendedprice * (1.000000 - l.discount)) AS volume, n2.name AS nation RETURN o_year,
       sum(CASE WHEN nation = $nation THEN volume ELSE 0.0 END) / sum(volume) AS mkt_share
ORDER BY o_year;
