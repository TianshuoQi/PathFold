MATCH(p:PERSON)
OPTIONAL MATCH(p)-[i:HASINTEREST]->(it:TAG) WHERE it.name=$tag
WITH p.id AS pid,count(i) AS ic MATCH (p:PERSON) WHERE (p.id = pid) WITH pid, ic, CASE WHEN (p.bi8MessageCount IS NULL) THEN 0 ELSE p.bi8MessageCount END AS mc WITH pid,100*ic+mc AS score WHERE score>0 MATCH(p:PERSON {id:pid}) OPTIONAL MATCH(p)-[k:KNOWS]-(friend:PERSON)
WITH pid,score,friend.id AS fid,count(k) AS multiplicity OPTIONAL MATCH(friend:PERSON {id:fid})-[fi:HASINTEREST]->(ft:TAG) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic OPTIONAL MATCH (friend:PERSON {id: fid}) WITH pid,score,fid,multiplicity,fic,coalesce(CASE WHEN (friend.bi8MessageCount > 0) THEN friend.bi8MessageCount ELSE 0 END, 0) AS fmc RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC LIMIT 100;
