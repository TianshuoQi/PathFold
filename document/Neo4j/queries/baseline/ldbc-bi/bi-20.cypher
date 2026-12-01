CALL {
  CALL gds.graph.drop('bi20_baseline_online', false)
  YIELD graphName
  RETURN count(*) AS droppedGraphs
}
CALL gds.graph.project.cypher(
  'bi20_baseline_online',
  'MATCH (p:Person) RETURN id(p) AS id',
    'MATCH
       (personA:Person)-[:KNOWS]-(personB:Person),
       (personA)-[saA:STUDY_AT]->(u:University)<-[saB:STUDY_AT]-(personB)
     RETURN
       id(personA) AS source,
       id(personB) AS target,
       min(abs(saA.classYear - saB.classYear)) + 1 AS weight'
)
YIELD graphName
WITH graphName
MATCH
  (company:Company {name: $company})<-[:WORK_AT]-(person1:Person),
  (person2:Person {id: $person2Id})
CALL gds.shortestPath.dijkstra.stream(graphName, {
  sourceNode: person1,
  targetNode: person2,
  relationshipWeightProperty: 'weight'
})
YIELD totalCost
WHERE person1.id <> $person2Id
WITH person1.id AS person1Id, totalCost AS totalWeight
WITH min(totalWeight) AS best,
     collect({person1Id: person1Id, totalWeight: totalWeight}) AS results
UNWIND results AS result
WITH result, best WHERE result.totalWeight = best
RETURN result.person1Id AS person1Id, result.totalWeight AS totalWeight
ORDER BY person1Id ASC
LIMIT 20
