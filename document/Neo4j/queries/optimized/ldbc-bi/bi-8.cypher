MATCH(p:Person)
OPTIONAL MATCH(p)-[i:HAS_INTEREST]->(it:Tag) WHERE it.name=$tag
WITH p,count(i) AS ic WITH p, ic, max(CASE WHEN (p.bi8MessageCount > 0) THEN p.bi8MessageCount ELSE 0 END) AS mc WITH p,100*ic+mc AS score WHERE score>0 OPTIONAL MATCH(p)-[k:KNOWS]-(friend:Person)
WITH p.id AS pid,score,friend.id AS fid,count(k) AS multiplicity OPTIONAL MATCH(friend:Person {id:fid})-[fi:HAS_INTEREST]->(ft:Tag) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic OPTIONAL MATCH (friend:Person {id: fid}) WITH pid,score,fid,multiplicity,fic,coalesce(CASE WHEN (friend.bi8MessageCount > 0) THEN friend.bi8MessageCount ELSE 0 END, 0) AS fmc RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC
LIMIT 100;
