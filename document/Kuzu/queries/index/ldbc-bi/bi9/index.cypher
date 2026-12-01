// BI9 uses the same ROOT_POST materialization as Neo4j index1.

DROP TABLE IF EXISTS ROOT_POST;
CREATE REL TABLE ROOT_POST(FROM COMMENT TO POST, FROM POST TO POST);

MATCH (post:POST)
CREATE (post)-[:ROOT_POST]->(post);

MATCH (comment:COMMENT)-[:REPLYOF*1..]->(post:POST)
WITH DISTINCT comment, post
CREATE (comment)-[:ROOT_POST]->(post);
