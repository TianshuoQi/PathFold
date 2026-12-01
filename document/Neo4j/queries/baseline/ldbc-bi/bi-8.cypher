MATCH(p:Person)
OPTIONAL MATCH(p)-[i:HAS_INTEREST]->(it:Tag) WHERE it.name=$tag
WITH p,count(i) AS ic
OPTIONAL MATCH(p)<-[:HAS_CREATOR]-(m:Message)-[:HAS_TAG]->(t:Tag)
WHERE t.name=$tag AND m.creationDate>$startDate AND m.creationDate<$endDate
WITH p,ic,count(m) AS mc
WITH p,100*ic+mc AS score WHERE score>0
OPTIONAL MATCH(p)-[k:KNOWS]-(friend:Person)
WITH p.id AS pid,score,friend.id AS fid,count(k) AS multiplicity
OPTIONAL MATCH(friend:Person {id:fid})-[fi:HAS_INTEREST]->(ft:Tag) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic
OPTIONAL MATCH(friend:Person {id:fid})<-[:HAS_CREATOR]-(fm:Message)-[:HAS_TAG]->(fmt:Tag)
WHERE fmt.name=$tag AND fm.creationDate>$startDate AND fm.creationDate<$endDate
WITH pid,score,fid,multiplicity,fic,count(fm) AS fmc
RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC
LIMIT 100;
