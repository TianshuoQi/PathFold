MATCH (tag:TAG {name: CAST("Moldavian_Soviet_Socialist_Republic", "STRING")})<-[:HASTAG]-(message1:COMMENT:POST)-[:HASCREATOR]->(person1:PERSON)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:PERSON)
OPTIONAL MATCH (person2)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[like:LIKES]-(person3:PERSON)
RETURN person1.id, count(DISTINCT like) AS authorityScore
ORDER BY authorityScore DESC, person1.id ASC
LIMIT 100;
