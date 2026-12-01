MATCH(p:PERSON)
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(ma:POST:COMMENT)-[:HASTAG]->(ta:TAG)
 WHERE ta.name=CAST("Untitled_Korn_album", "STRING") AND ma.creationDate >= CAST("2012-12-23T00:00:00", "TIMESTAMP") AND ma.creationDate < CAST("2013-01-22T00:00:00", "TIMESTAMP")
 WITH p,count(DISTINCT ma) AS cmA WHERE cmA>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fa:PERSON)<-[:HASCREATOR]-(fma:POST:COMMENT)-[:HASTAG]->(fta:TAG)
 WHERE fta.name=CAST("Untitled_Korn_album", "STRING") AND fma.creationDate >= CAST("2012-12-23T00:00:00", "TIMESTAMP") AND fma.creationDate < CAST("2013-01-22T00:00:00", "TIMESTAMP")
 WITH p,cmA,count(DISTINCT fa) AS cpA WHERE cpA <= CAST("3", "INT64")
 OPTIONAL MATCH(p)<-[:HASCREATOR]-(mb:POST:COMMENT)-[:HASTAG]->(tb:TAG)
 WHERE tb.name=CAST("Nightflight_to_Venus", "STRING") AND mb.creationDate >= CAST("2010-06-23T00:00:00", "TIMESTAMP") AND mb.creationDate < CAST("2010-07-23T00:00:00", "TIMESTAMP")
 WITH p,cmA,count(DISTINCT mb) AS cmB WHERE cmB>0
 OPTIONAL MATCH(p)-[:KNOWS]-(fb:PERSON)<-[:HASCREATOR]-(fmb:POST:COMMENT)-[:HASTAG]->(ftb:TAG)
 WHERE ftb.name=CAST("Nightflight_to_Venus", "STRING") AND fmb.creationDate >= CAST("2010-06-23T00:00:00", "TIMESTAMP") AND fmb.creationDate < CAST("2010-07-23T00:00:00", "TIMESTAMP")
 WITH p,cmA,cmB,count(DISTINCT fb) AS cpB WHERE cpB <= CAST("3", "INT64")
 RETURN p.id,cmA,cmB ORDER BY cmA+cmB DESC,p.id ASC LIMIT 20;
