MATCH(p:PERSON)
 OPTIONAL MATCH(p)-[i:HASINTEREST]->(it:TAG) WHERE it.name=CAST("10.000_Nights_of_Thunder", "STRING")
 WITH p,count(i) AS ic
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(m:POST:COMMENT)-[:HASTAG]->(t:TAG)
 WHERE t.name=CAST("10.000_Nights_of_Thunder", "STRING") AND m.creationDate > CAST("2010-06-16T00:00:00", "TIMESTAMP") AND m.creationDate < CAST("2010-06-29T00:00:00", "TIMESTAMP")
 WITH p,ic,count(m) AS mc
 WITH p,100*ic+mc AS score WHERE score>0
 OPTIONAL MATCH(p)-[k:KNOWS]-(friend:PERSON)
 WITH p,score,friend,count(k) AS multiplicity
 OPTIONAL MATCH(friend)-[fi:HASINTEREST]->(ft:TAG) WHERE ft.name=CAST("10.000_Nights_of_Thunder", "STRING")
 WITH p,score,friend,multiplicity,count(fi) AS fic
 OPTIONAL MATCH(friend)<-[:HASCREATOR]-(fm:POST:COMMENT)-[:HASTAG]->(fmt:TAG)
 WHERE fmt.name=CAST("10.000_Nights_of_Thunder", "STRING") AND fm.creationDate > CAST("2010-06-16T00:00:00", "TIMESTAMP") AND fm.creationDate < CAST("2010-06-29T00:00:00", "TIMESTAMP")
 WITH p,score,friend,multiplicity,fic,count(fm) AS fmc
 WITH p,score,friend,multiplicity,100*fic+fmc AS friendScore
 RETURN p.id,score,sum(multiplicity*friendScore) AS friendsScore
 ORDER BY score+friendsScore DESC,p.id ASC LIMIT 100;
