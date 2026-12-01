// Snapshot rebuild on the optimized copy only; do not query during this step.
MATCH(n:Person)
SET n.bi16MessageCountA=0, n.bi16MessageCountB=0;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tagA AND m.creationDate>=$dateA AND m.creationDate<$dateA+duration({days:1})
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountA=value;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tagB AND m.creationDate>=$dateB AND m.creationDate<$dateB+duration({days:1})
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountB=value;
