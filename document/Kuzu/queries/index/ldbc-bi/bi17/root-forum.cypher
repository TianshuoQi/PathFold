// BI17 reads ROOT_FORUM: one edge from each message to the forum of its root
// post (ROOT_POST, built by bi3, followed by CONTAINEROF), as on Neo4j and NeuG.
// Remove artifacts from superseded Kuzu-only experiments.

ALTER TABLE POST DROP IF EXISTS rootPostId;
ALTER TABLE POST DROP IF EXISTS rootForumId;
ALTER TABLE COMMENT DROP IF EXISTS rootPostId;
ALTER TABLE COMMENT DROP IF EXISTS rootForumId;
DROP TABLE IF EXISTS BI17_MESSAGE_CONTEXT;

DROP TABLE IF EXISTS ROOT_FORUM;
CREATE REL TABLE ROOT_FORUM(FROM POST TO FORUM, FROM COMMENT TO FORUM);

MATCH (message:POST)-[:ROOT_POST]->(:POST)<-[:CONTAINEROF]-(forum:FORUM)
CREATE (message)-[:ROOT_FORUM]->(forum);

MATCH (message:COMMENT)-[:ROOT_POST]->(:POST)<-[:CONTAINEROF]-(forum:FORUM)
CREATE (message)-[:ROOT_FORUM]->(forum);
