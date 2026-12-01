MATCH (person1:Person)
OPTIONAL MATCH (person1)<-[:HAS_CREATOR]-(messageA:Message)-[:HAS_TAG]->(:Tag {name: $tagA})
WHERE messageA.creationDate >= $dateA AND messageA.creationDate < $dateA + duration({days: 1})
WITH person1, count(DISTINCT messageA) AS messageCountA
WHERE messageCountA > 0
OPTIONAL MATCH (person1)<-[:HAS_CREATOR]-(messageB:Message)-[:HAS_TAG]->(:Tag {name: $tagB})
WHERE messageB.creationDate >= $dateB AND messageB.creationDate < $dateB + duration({days: 1})
WITH person1, messageCountA, count(DISTINCT messageB) AS messageCountB
WHERE messageCountB > 0
OPTIONAL MATCH (person1)-[:KNOWS]-(friendA:Person)<-[:HAS_CREATOR]-(friendMessageA:Message)-[:HAS_TAG]->(:Tag {name: $tagA})
WHERE friendMessageA.creationDate >= $dateA AND friendMessageA.creationDate < $dateA + duration({days: 1})
WITH person1, messageCountA, messageCountB, count(DISTINCT friendA) AS friendCountA
WHERE friendCountA <= $maxKnowsLimit
OPTIONAL MATCH (person1)-[:KNOWS]-(friendB:Person)<-[:HAS_CREATOR]-(friendMessageB:Message)-[:HAS_TAG]->(:Tag {name: $tagB})
WHERE friendMessageB.creationDate >= $dateB AND friendMessageB.creationDate < $dateB + duration({days: 1})
WITH person1, messageCountA, messageCountB, count(DISTINCT friendB) AS friendCountB
WHERE friendCountB <= $maxKnowsLimit
RETURN person1.id AS personId, messageCountA, messageCountB
ORDER BY messageCountA + messageCountB DESC, personId ASC
LIMIT 20
