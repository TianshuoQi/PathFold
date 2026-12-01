MATCH(p:PERSON)
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(ma:POST:COMMENT)-[:HASTAG]->(ta:TAG)
 WHERE ta.name=CAST("Paradorn_Srichaphan", "STRING") AND ma.creationDate >= CAST("2012-02-21T00:00:00", "TIMESTAMP") AND ma.creationDate < CAST("2012-03-22T00:00:00", "TIMESTAMP")
 WITH p,count(DISTINCT ma) AS cmA WHERE cmA>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fa:PERSON)<-[:HASCREATOR]-(fma:POST:COMMENT)-[:HASTAG]->(fta:TAG)
 WHERE fta.name=CAST("Paradorn_Srichaphan", "STRING") AND fma.creationDate >= CAST("2012-02-21T00:00:00", "TIMESTAMP") AND fma.creationDate < CAST("2012-03-22T00:00:00", "TIMESTAMP")
 WITH p,cmA,count(DISTINCT fa) AS cpA WHERE cpA <= CAST("4", "INT64")
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(mb:POST:COMMENT)-[:HASTAG]->(tb:TAG)
 WHERE tb.name=CAST("Bulgaria", "STRING") AND mb.creationDate >= CAST("2011-02-02T00:00:00", "TIMESTAMP") AND mb.creationDate < CAST("2011-03-04T00:00:00", "TIMESTAMP")
 WITH p,cmA,count(DISTINCT mb) AS cmB WHERE cmB>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fb:PERSON)<-[:HASCREATOR]-(fmb:POST:COMMENT)-[:HASTAG]->(ftb:TAG)
 WHERE ftb.name=CAST("Bulgaria", "STRING") AND fmb.creationDate >= CAST("2011-02-02T00:00:00", "TIMESTAMP") AND fmb.creationDate < CAST("2011-03-04T00:00:00", "TIMESTAMP")
 WITH p,cmA,cmB,count(DISTINCT fb) AS cpB WHERE cpB <= CAST("4", "INT64")
 RETURN p.id,cmA,cmB ORDER BY cmA+cmB DESC,p.id ASC LIMIT 20;
