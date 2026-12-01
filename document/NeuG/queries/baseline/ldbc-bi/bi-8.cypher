MATCH(p:PERSON)
 OPTIONAL MATCH(p)-[i:HASINTEREST]->(it:TAG) WHERE it.name=$tag
 WITH p,count(i) AS ic
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
 WHERE t.name=$tag AND m.creationDate > $startDate AND m.creationDate < $endDate
 WITH p,ic,count(m) AS mc
 WITH p,100*ic+mc AS score WHERE score>0
 OPTIONAL MATCH(p)-[k:KNOWS]-(friend:PERSON)
 WITH p,score,friend,count(k) AS multiplicity
 OPTIONAL MATCH(friend)-[fi:HASINTEREST]->(ft:TAG) WHERE ft.name=$tag
 WITH p,score,friend,multiplicity,count(fi) AS fic
 OPTIONAL MATCH(friend)<-[:HASCREATOR]-(fm:POST:COMMENT)-[:HASTAG]->(fmt:TAG)
 WHERE fmt.name=$tag AND fm.creationDate > $startDate AND fm.creationDate < $endDate
 WITH p,score,friend,multiplicity,fic,count(fm) AS fmc
 WITH p,score,friend,multiplicity,100*fic+fmc AS friendScore
 RETURN p.id,score,sum(multiplicity*friendScore) AS friendsScore
 ORDER BY score+friendsScore DESC,p.id ASC LIMIT 100;
