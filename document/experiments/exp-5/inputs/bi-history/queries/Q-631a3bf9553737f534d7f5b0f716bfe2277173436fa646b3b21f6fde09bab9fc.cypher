MATCH (startPerson:PERSON)
WHERE startPerson.id = CAST("6597069767592", "INT64")
WITH startPerson, CAST("3", "INT64") AS minPathDistance
MATCH (startPerson)-[path:KNOWS* SHORTEST 1..4]-(expertCandidatePerson:PERSON)
WITH expertCandidatePerson, length(path) AS distance, minPathDistance
WHERE minPathDistance <> 1 AND distance >= minPathDistance
WITH DISTINCT expertCandidatePerson
MATCH
  (expertCandidatePerson)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE),
  (expertCandidatePerson)<-[:HASCREATOR]-(message:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(tagClass:TAGCLASS)
WHERE country.name = CAST("United_Kingdom", "STRING")
  AND tagClass.name = CAST("AmericanFootballPlayer", "STRING")
MATCH (message)-[:HASTAG]->(tag:TAG)
WITH expertCandidatePerson.id AS personId, tag.name AS tagName, count(DISTINCT message) AS messageCount
RETURN personId, tagName, messageCount
ORDER BY messageCount DESC, tagName ASC, personId ASC
LIMIT 100
