// Deduplicate each author/liker pair before the FILL-rewritten aggregation.
MATCH (tag:Tag {name: 'The_Bootleg_Series_Vol._4:_Bob_Dylan_Live_1966,_The_Royal_Albert_Hall_Concert'})<-[:HASTAG]-(message1:COMMENT:POST)-[:HASCREATOR]->(person1:Person)
OPTIONAL MATCH (message1)<-[:LIKES]-(person2:Person)
WITH DISTINCT person1, person2
OPTIONAL MATCH (person2)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[like:LIKES]-(person3:Person)
WITH person1, person2, count(person3) AS likerCount
RETURN person1.id, sum(likerCount) AS authorityScore
ORDER BY authorityScore DESC, person1.id ASC
LIMIT 100