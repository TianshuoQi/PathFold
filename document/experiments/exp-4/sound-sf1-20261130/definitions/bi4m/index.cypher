// ROOT_POST from bi3/index.cypher (dependency, not timed)
DROP TABLE IF EXISTS ROOT_POST;
CREATE REL TABLE IF NOT EXISTS ROOT_POST(from Comment to Post, from Post to Post);
FILL ROOT_POST() FROM (
MATCH (post:Post)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST)
RETURN DISTINCT message.id, post.id);

CREATE REL TABLE IF NOT EXISTS BI4_MESSAGE_COUNT(FROM FORUM TO PERSON, messageCount INT64);
FILL BI4_MESSAGE_COUNT() FROM (
  MATCH (forum:FORUM)-[:CONTAINEROF]->(:POST)<-[:ROOT_POST]-(message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON)
  RETURN forum.id, person.id, count(*)
);
