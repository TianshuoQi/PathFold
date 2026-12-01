// Snapshot rebuild on the optimized copy only; do not query during this step.
MATCH(n:PERSON)
SET n.bi16MessageCountA=0, n.bi16MessageCountB=0;
MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE t.name=$tagA AND m.creationDate>=CAST($dateA AS TIMESTAMP) AND m.creationDate<CAST($dateA AS TIMESTAMP)+duration('1 day')
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountA=value;
MATCH(p:PERSON)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE t.name=$tagB AND m.creationDate>=CAST($dateB AS TIMESTAMP) AND m.creationDate<CAST($dateB AS TIMESTAMP)+duration('1 day')
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountB=value;
