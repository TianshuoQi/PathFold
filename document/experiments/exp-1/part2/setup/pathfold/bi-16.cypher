// BI16 PathFold: run once per authoritative parameter group before query timing.
// The source index.cypher only repeats the zero initialization already below.
// SOURCE: Neo4j/queries/index/ldbc-bi/bi16/parameter.cypher
MATCH(n:Person)
SET n.bi16MessageCountA=0, n.bi16MessageCountB=0;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tagA AND date(m.creationDate)=date($dateA)
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountA=value;
MATCH(p:Person)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tagB AND date(m.creationDate)=date($dateB)
WITH p,count(DISTINCT m) AS value
SET p.bi16MessageCountB=value;
