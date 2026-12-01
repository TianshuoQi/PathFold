MATCH (rg:Region {name: $region})
CALL (rg) {
  UNWIND $VQ8 AS row
  WITH row WHERE row[1] = id(rg)
  RETURN apoc.map.fromPairs(collect([toString(row[0]), true])) AS inRegion
}
MATCH (p:Part)
WHERE p.type = $type
WITH inRegion, p
MATCH (p)<-[:L_PART]-(l:Lineitem)-[:L_SUPP]->(s:Supplier)-[:S_NATION]->(n2:Nation),
      (l)-[:L_ORDER]->(o:Orders)
WHERE inRegion[toString(id(o))]
  AND o.orderdate >= date('1995-01-01') AND o.orderdate <= date('1996-12-31')
WITH CASE WHEN o.orderdate < date('1996-01-01') THEN 1995 ELSE 1996 END AS o_year,
     l.extendedprice * (1.0 - l.discount) AS volume, n2.name AS nation
RETURN o_year,
       sum(CASE WHEN nation = $nation THEN volume ELSE 0.0 END) / sum(volume) AS mkt_share
ORDER BY o_year
