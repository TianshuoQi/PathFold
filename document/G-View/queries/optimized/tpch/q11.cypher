MATCH (n:Nation)
WHERE n.name = $nation
WITH id(n) AS key
CALL (key) {
  UNWIND $VQ11 AS row
  WITH row WHERE row[0] = key
  RETURN collect(row[1])[0] AS stockValue
}
WITH stockValue * $fraction AS threshold
MATCH (p:Part)<-[:PS_PART]-(ps2:PartSupp)-[:PS_SUPP]->(s2:Supplier)-[:S_NATION]->(n2:Nation)
WHERE n2.name = $nation
WITH p, threshold, sum(ps2.supplycost * ps2.availqty) AS value
WHERE value > threshold
RETURN p.id AS ps_partkey, value
ORDER BY value DESC
