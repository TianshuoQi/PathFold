// BI2 PathFold: run once per authoritative parameter group before query timing.
// The source index.cypher only repeats the zero initialization already below.
// SOURCE: Neo4j/queries/index/ldbc-bi/bi2/parameter.cypher
MATCH(n:Tag) SET n.bi2Window1MessageCount=0, n.bi2Window2MessageCount=0;
MATCH(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE m.creationDate>=$date AND m.creationDate<$date+duration({days:100})
WITH t,count(m) AS value
SET t.bi2Window1MessageCount=value;

MATCH(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE m.creationDate>=$date+duration({days:100}) AND m.creationDate<$date+duration({days:200})
WITH t,count(m) AS value
SET t.bi2Window2MessageCount=value;
