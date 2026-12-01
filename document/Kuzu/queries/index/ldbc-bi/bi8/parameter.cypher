// Snapshot rebuild on the optimized copy only; do not query during this step.
MATCH(n:PERSON) SET n.bi8MessageCount=0;
MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE t.name=$tag AND m.creationDate>$startDate AND m.creationDate<$endDate
WITH p,count(m) AS value
SET p.bi8MessageCount=value;
