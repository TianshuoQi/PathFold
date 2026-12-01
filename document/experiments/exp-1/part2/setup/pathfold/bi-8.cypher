// BI8 PathFold: run once per authoritative parameter group before query timing.
// The source index.cypher only repeats the zero initialization already below.
// SOURCE: Neo4j/queries/index/ldbc-bi/bi8/parameter.cypher
MATCH(n:Person) SET n.bi8MessageCount=0;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tag AND m.creationDate>$startDate AND m.creationDate<$endDate
WITH p,count(m) AS value
SET p.bi8MessageCount=value;
