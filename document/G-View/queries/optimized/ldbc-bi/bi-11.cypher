CALL {
  UNWIND $VPERSON_COUNTRY AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS pc
}
CALL {
  UNWIND $VSCK AS r
  UNWIND [[r[0], r[1]], [r[1], r[0]]] AS e
  WITH e[0] AS x, collect([e[1], r[2]]) AS adjacent
  RETURN apoc.map.fromPairs(collect([toString(x), adjacent])) AS sck
}
MATCH (country:Country {name: $country})
MATCH (a:Person) WHERE pc[toString(id(a))] = id(country)
UNWIND coalesce(sck[toString(id(a))], []) AS e1
MATCH (b:Person) WHERE id(b) = e1[0]
MATCH ()-[k1:KNOWS]->() WHERE id(k1) = e1[1]
WITH a, b, k1
WHERE a.id < b.id
  AND $startDate <= k1.creationDate AND k1.creationDate <= $endDate
WITH DISTINCT a, b
WITH collect([a, b]) AS rows
CALL {
  UNWIND $VSCK AS r
  UNWIND [[r[0], r[1]], [r[1], r[0]]] AS e
  WITH e[0] AS x, collect([e[1], r[2]]) AS adjacent
  RETURN apoc.map.fromPairs(collect([toString(x), adjacent])) AS sck
}
UNWIND rows AS row
WITH sck, row[0] AS a, row[1] AS b
UNWIND coalesce(sck[toString(id(b))], []) AS e2
MATCH (c:Person) WHERE id(c) = e2[0]
MATCH ()-[k2:KNOWS]->() WHERE id(k2) = e2[1]
WITH a, b, c, k2
WHERE b.id < c.id
  AND $startDate <= k2.creationDate AND k2.creationDate <= $endDate
WITH DISTINCT a, b, c
MATCH (c)-[k3:KNOWS]-(a)
WHERE $startDate <= k3.creationDate AND k3.creationDate <= $endDate
WITH DISTINCT a, b, c
RETURN count(*) AS count
