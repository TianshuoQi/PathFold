MATCH (:PLACE {name: CAST("China", "STRING")})<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(person:PERSON)<-[:HASMODERATOR]-(forum:FORUM)-[:CONTAINEROF]->(post:POST)<-[:REPLYOF*0..4294967295]-(message:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(:TAGCLASS {name: CAST("AmericanFootballPlayer", "STRING")})
RETURN forum.id, forum.title, forum.creationDate, person.id, count(DISTINCT message) AS messageCount
ORDER BY messageCount DESC, forum.id ASC
LIMIT 20
