MATCH (person1:PERSON)<-[:HASCREATOR]-(messageA:COMMENT:POST)-[:HASTAG]->(:TAG {name: $tagA})
WHERE $dateA <= messageA.creationDate
  AND messageA.creationDate < $dateAEnd
WITH person1, count(DISTINCT messageA) AS messageCountA
OPTIONAL MATCH (person1)-[:KNOWS]-(person2A:PERSON)<-[:HASCREATOR]-(message2A:COMMENT:POST)-[:HASTAG]->(tagA:TAG {name: $tagA})
WHERE $dateA <= message2A.creationDate
  AND message2A.creationDate < $dateAEnd
WITH person1, messageCountA, count(DISTINCT person2A) AS friendCountA
WHERE friendCountA <= $maxKnowsLimit
MATCH (person1)<-[:HASCREATOR]-(messageB:COMMENT:POST)-[:HASTAG]->(:TAG {name: $tagB})
WHERE $dateB <= messageB.creationDate
  AND messageB.creationDate < $dateBEnd
WITH person1, messageCountA, count(DISTINCT messageB) AS messageCountB
OPTIONAL MATCH (person1)-[:KNOWS]-(person2B:PERSON)<-[:HASCREATOR]-(message2B:COMMENT:POST)-[:HASTAG]->(tagB:TAG {name: $tagB})
WHERE $dateB <= message2B.creationDate
  AND message2B.creationDate < $dateBEnd
WITH person1, messageCountA, messageCountB, count(DISTINCT person2B) AS friendCountB
WHERE friendCountB <= $maxKnowsLimit
RETURN
  person1.id,
  messageCountA,
  messageCountB
ORDER BY messageCountA + messageCountB DESC, person1.id ASC
LIMIT 20
