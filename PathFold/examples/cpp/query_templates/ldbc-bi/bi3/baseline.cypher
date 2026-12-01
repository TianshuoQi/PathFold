MATCH (:PLACE {name: '{}'})<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)<-[:HASMODERATOR]-(forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..]-(message:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(:TAGCLASS {name: '{}'})
RETURN forum.id, forum.title, forum.creationDate, person.id, count(DISTINCT message) AS messageCount
ORDER BY messageCount DESC, forum.id ASC
LIMIT 20
