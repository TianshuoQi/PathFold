MATCH (startPerson:Person {id: $personId})
CALL apoc.path.subgraphNodes(startPerson, {
  relationshipFilter: 'KNOWS',
  minLevel: 1,
  maxLevel: $minPathDistance-1
})
YIELD node
WITH startPerson, collect(DISTINCT node) AS nodesCloserThanMinPathDistance
CALL apoc.path.subgraphNodes(startPerson, {
  relationshipFilter: 'KNOWS',
  minLevel: 1,
  maxLevel: $maxPathDistance
})
YIELD node
WITH nodesCloserThanMinPathDistance, collect(DISTINCT node) AS nodesCloserThanMaxPathDistance
WITH [n IN nodesCloserThanMaxPathDistance WHERE NOT n IN nodesCloserThanMinPathDistance] AS expertCandidatePersons
CALL {
  UNWIND $VPERSON_COUNTRY AS row
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row[1]])) AS countries
}
MATCH (country:Country {name: $country})
UNWIND expertCandidatePersons AS expertCandidatePerson
MATCH (expertCandidatePerson)<-[:HAS_CREATOR]-(message:Message)-[:HAS_TAG]->(:Tag)-[:HAS_TYPE]->
      (:TagClass {name: $tagClass})
WHERE countries[toString(id(expertCandidatePerson))] = id(country)
MATCH (message)-[:HAS_TAG]->(tag:Tag)
RETURN expertCandidatePerson.id, tag.name, count(DISTINCT message) AS messageCount
ORDER BY messageCount DESC, tag.name ASC, expertCandidatePerson.id ASC
LIMIT 100
