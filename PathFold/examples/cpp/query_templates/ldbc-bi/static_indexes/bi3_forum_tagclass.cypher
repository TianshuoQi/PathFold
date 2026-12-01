FILL BI3_FORUM_TAGCLASS() FROM (
  MATCH (forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:ROOT_POST]-(message:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(tagClass:TAGCLASS)
  RETURN forum.id, tagClass.id, count(DISTINCT message)
);
