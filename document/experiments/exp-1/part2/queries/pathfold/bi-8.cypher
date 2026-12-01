MATCH(p:Person)
OPTIONAL MATCH(p)-[i:HAS_INTEREST]->(it:Tag) WHERE it.name=$tag
WITH p,count(i) AS ic
WITH p,100*ic+p.bi8MessageCount AS score
WHERE score>0
OPTIONAL MATCH(p)-[k:KNOWS]-(friend:Person)
WITH p.id AS pid,score,friend.id AS fid,count(k) AS multiplicity
OPTIONAL MATCH(friend:Person {id:fid})-[fi:HAS_INTEREST]->(ft:Tag) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic
OPTIONAL MATCH(friend:Person {id:fid})
WITH pid,score,multiplicity,fic,coalesce(friend.bi8MessageCount,0) AS fmc
RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC LIMIT 100;
