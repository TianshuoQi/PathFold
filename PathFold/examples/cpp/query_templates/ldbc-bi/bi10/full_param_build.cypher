FILL {}() FROM (
  MATCH (startPerson:PERSON)
  WHERE startPerson.id = {}
  WITH startPerson, {} AS minPathDistance
  MATCH (startPerson)-[path:KNOWS* SHORTEST 1..{}]-(expertCandidatePerson:PERSON)
  WITH expertCandidatePerson, length(path) AS distance, minPathDistance
  WHERE distance >= minPathDistance
  WITH DISTINCT expertCandidatePerson
  MATCH
    (expertCandidatePerson)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE),
    (expertCandidatePerson)<-[:HASCREATOR]-(message:COMMENT:POST)-[:HASTAG]->(:TAG)-[:HASTYPE]->(tagClass:TAGCLASS)
  WHERE country.name = {}
    AND tagClass.name = {}
  MATCH (message)-[:HASTAG]->(tag:TAG)
  WITH expertCandidatePerson.id AS personId, tag.id AS tagId, count(DISTINCT message) AS messageCount
  WHERE messageCount > 0
  RETURN personId, tagId, messageCount
);
