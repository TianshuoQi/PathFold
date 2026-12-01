MATCH(p:PERSON)
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(ma:POST:COMMENT)-[:HASTAG]->(ta:TAG)
 WHERE ta.name=$tagA AND ma.creationDate >= $dateAStart AND ma.creationDate < $dateAEnd
 WITH p,count(DISTINCT ma) AS cmA WHERE cmA>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fa:PERSON)<-[:HASCREATOR]-(fma:POST:COMMENT)-[:HASTAG]->(fta:TAG)
 WHERE fta.name=$tagA AND fma.creationDate >= $dateAStart AND fma.creationDate < $dateAEnd
 WITH p,cmA,count(DISTINCT fa) AS cpA WHERE cpA <= $maxKnowsLimit
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(mb:POST:COMMENT)-[:HASTAG]->(tb:TAG)
 WHERE tb.name=$tagB AND mb.creationDate >= $dateBStart AND mb.creationDate < $dateBEnd
 WITH p,cmA,count(DISTINCT mb) AS cmB WHERE cmB>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fb:PERSON)<-[:HASCREATOR]-(fmb:POST:COMMENT)-[:HASTAG]->(ftb:TAG)
 WHERE ftb.name=$tagB AND fmb.creationDate >= $dateBStart AND fmb.creationDate < $dateBEnd
 WITH p,cmA,cmB,count(DISTINCT fb) AS cpB WHERE cpB <= $maxKnowsLimit
 RETURN p.id,cmA,cmB ORDER BY cmA+cmB DESC,p.id ASC LIMIT 20;
