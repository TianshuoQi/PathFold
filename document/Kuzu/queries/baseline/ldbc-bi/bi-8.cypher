MATCH(p:PERSON)
OPTIONAL MATCH(p)-[i:HASINTEREST]->(it:TAG) WHERE it.name=$tag
WITH p.id AS pid,count(i) AS ic
MATCH(p:PERSON {id:pid})
OPTIONAL MATCH(p)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
WHERE t.name=$tag AND m.creationDate>$startDate AND m.creationDate<$endDate
WITH pid,ic,count(m) AS mc
WITH pid,100*ic+mc AS score WHERE score>0
MATCH(p:PERSON {id:pid}) OPTIONAL MATCH(p)-[k:KNOWS]-(friend:PERSON)
WITH pid,score,friend.id AS fid,count(k) AS multiplicity
OPTIONAL MATCH(friend:PERSON {id:fid})-[fi:HASINTEREST]->(ft:TAG) WHERE ft.name=$tag
WITH pid,score,fid,multiplicity,count(fi) AS fic
OPTIONAL MATCH(friend:PERSON {id:fid})<-[:HASCREATOR]-(fm:POST:COMMENT)-[:HASTAG]->(fmt:TAG)
WHERE fmt.name=$tag AND fm.creationDate>$startDate AND fm.creationDate<$endDate

WITH pid,score,fid,multiplicity,fic,count(fm) AS fmc
RETURN pid AS personId,score,coalesce(sum(multiplicity*(100*fic+fmc)),0) AS friendsScore
ORDER BY score+friendsScore DESC,personId ASC LIMIT 100;
