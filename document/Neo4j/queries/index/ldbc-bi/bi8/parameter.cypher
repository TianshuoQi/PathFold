// Snapshot rebuild on the optimized copy only; do not query during this step.
MATCH(n:Person) SET n.bi8MessageCount=0;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tag AND m.creationDate>$startDate AND m.creationDate<$endDate
WITH p,count(m) AS value
SET p.bi8MessageCount=value;
