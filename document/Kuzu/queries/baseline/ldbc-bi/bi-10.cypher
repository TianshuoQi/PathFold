MATCH (startPerson:PERSON {id: $personId})-[path:KNOWS* SHORTEST 1..$maxPathDistance]-(expertCandidatePerson:PERSON)
WHERE $minPathDistance <> 1 AND length(path) >= $minPathDistance
  AND length(path) <= $maxPathDistance
WITH expertCandidatePerson
MATCH (expertCandidatePerson)-[:ISLOCATEDIN]->(city:PLACE)-[:ISPARTOF]->(country:PLACE {name: $country})
WHERE city.type = 'City'
  AND country.type = 'Country'
MATCH (expertCandidatePerson)<-[:HASCREATOR]-(message:POST:COMMENT)-[:HASTAG]->(:TAG)-[:HASTYPE]->(:TAGCLASS {name: $tagClass})
MATCH (message)-[:HASTAG]->(tag:TAG)
WITH
  expertCandidatePerson.id AS personId,
  tag.name AS tagName,
  count(DISTINCT message) AS messageCount
WHERE $minPathDistance <> 1
RETURN personId,tagName,messageCount
ORDER BY messageCount DESC, tagName ASC, personId ASC
LIMIT 100
