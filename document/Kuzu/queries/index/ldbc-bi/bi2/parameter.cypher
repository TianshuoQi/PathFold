// Snapshot rebuild on the optimized copy only; do not query during this step.
MATCH(n:TAG) SET n.bi2Window1MessageCount=0, n.bi2Window2MessageCount=0;
MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE m.creationDate>=CAST($date AS TIMESTAMP) AND m.creationDate<CAST($date AS TIMESTAMP)+duration('100 days')
WITH t,count(m) AS value
SET t.bi2Window1MessageCount=value;
MATCH(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE m.creationDate>=CAST($date AS TIMESTAMP)+duration('100 days') AND m.creationDate<CAST($date AS TIMESTAMP)+duration('200 days')
WITH t,count(m) AS value
SET t.bi2Window2MessageCount=value;
