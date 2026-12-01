CALL {
  UNWIND $VBI16 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), [row[1], row[2]]])) AS vc
}
MATCH(p:Person) WHERE vc[toString(id(p))][0]>0 AND vc[toString(id(p))][1]>0
OPTIONAL MATCH(p)-[:KNOWS]-(fa:Person) WHERE vc[toString(id(fa))][0]>0
WITH p.id AS personId,vc[toString(id(p))][0] AS messageCountA,vc[toString(id(p))][1] AS messageCountB,count(DISTINCT fa) AS cpA
WHERE cpA<=$maxKnowsLimit
WITH collect([personId, messageCountA, messageCountB]) AS rows
CALL {
  UNWIND $VBI16 AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), [row[1], row[2]]])) AS vc
}
UNWIND rows AS x
WITH vc, x[0] AS personId, x[1] AS messageCountA, x[2] AS messageCountB
MATCH(p:Person {id:personId})
OPTIONAL MATCH(p)-[:KNOWS]-(fb:Person) WHERE vc[toString(id(fb))][1]>0
WITH personId,messageCountA,messageCountB,count(DISTINCT fb) AS cpB
WHERE cpB<=$maxKnowsLimit
RETURN personId,messageCountA,messageCountB ORDER BY messageCountA+messageCountB DESC,personId ASC LIMIT 20
