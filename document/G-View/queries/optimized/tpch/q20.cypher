MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(:Supplier)-[:S_NATION]->(n:Nation)
WHERE p.name STARTS WITH $color AND n.name = $nation
WITH DISTINCT ps
WITH collect(ps) AS candidates
CALL (candidates) {
  WITH apoc.map.fromPairs([c IN candidates | [toString(id(c)), true]]) AS wanted
  UNWIND $VQ20 AS row
  WITH wanted, row WHERE wanted[toString(row[0])]
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS quantities
}
UNWIND candidates AS ps
WITH ps, quantities[toString(id(ps))] AS qty
WHERE qty > 0.0
WITH ps, qty
WHERE ps.availqty > 0.5 * qty
MATCH (ps)-[:PS_SUPP]->(s:Supplier)
RETURN DISTINCT s.name AS s_name, s.address AS s_address
ORDER BY s_name
