MATCH (rg:Region {name: $region})
CALL (rg) {
  UNWIND $VQ2 AS row
  WITH row WHERE row[2] = id(rg)
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS regional
}
MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(s:Supplier)
WHERE p.size = $size AND p.type ENDS WITH $type AND regional[toString(id(s))] IS NOT NULL
WITH rg, p, min(ps.supplycost) AS minCost
WITH rg, collect([p, minCost]) AS groups
CALL (rg) {
  UNWIND $VQ2 AS row
  WITH row WHERE row[2] = id(rg)
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS regional
}
UNWIND groups AS g
WITH regional, g[0] AS p, g[1] AS minCost
MATCH (p)<-[:PS_PART]-(ps2:PartSupp)-[:PS_SUPP]->(s2:Supplier)
WHERE regional[toString(id(s2))] IS NOT NULL AND ps2.supplycost = minCost
MATCH (n2:Nation) WHERE id(n2) = regional[toString(id(s2))]
RETURN s2.acctbal AS s_acctbal, s2.name AS s_name, n2.name AS n_name, p.id AS p_partkey,
       p.mfgr AS p_mfgr, s2.address AS s_address, s2.phone AS s_phone, s2.comment AS s_comment
ORDER BY s_acctbal DESC, n_name, s_name, p_partkey
LIMIT 100
