// BI4 uses the shared ROOT_POST materialization for online message counts.
DROP TABLE IF EXISTS ROOT_POST;
CREATE REL TABLE ROOT_POST(FROM COMMENT TO POST, FROM POST TO POST);

MATCH (post:POST)
CREATE (post)-[:ROOT_POST]->(post);

MATCH (post:POST)<-[:REPLYOF*1..]-(message:COMMENT)
WITH DISTINCT message, post
CREATE (message)-[:ROOT_POST]->(post);
