MATCH(p:Person) WHERE p.bi16MessageCountA>0 AND p.bi16MessageCountB>0
OPTIONAL MATCH(p)-[:KNOWS]-(fa:Person) WHERE fa.bi16MessageCountA>0
WITH p.id AS personId,p.bi16MessageCountA AS messageCountA,p.bi16MessageCountB AS messageCountB,count(DISTINCT fa) AS cpA
WHERE cpA<=$maxKnowsLimit
MATCH(p:Person {id:personId})
OPTIONAL MATCH(p)-[:KNOWS]-(fb:Person) WHERE fb.bi16MessageCountB>0
WITH personId,messageCountA,messageCountB,count(DISTINCT fb) AS cpB
WHERE cpB<=$maxKnowsLimit
RETURN personId,messageCountA,messageCountB ORDER BY messageCountA+messageCountB DESC,personId ASC LIMIT 20;
