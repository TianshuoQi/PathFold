MATCH (tag:TAG {name: CAST("South_Georgia_and_the_South_Sandwich_Islands", "STRING")})<-[:HASTAG]-(message1:COMMENT:POST)-[:HASCREATOR]->(person1:PERSON)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:PERSON)
OPTIONAL MATCH (person2)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[like:LIKES]-(person3:PERSON)
RETURN person1.id, count(DISTINCT like) AS authorityScore
ORDER BY authorityScore DESC, person1.id ASC
LIMIT 100;
