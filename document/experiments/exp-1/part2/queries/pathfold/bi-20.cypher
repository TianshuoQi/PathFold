CALL {
  CALL gds.graph.drop('bi20_optimized', false) YIELD graphName
  RETURN count(*) AS droppedGraphs
}
CALL gds.graph.project.cypher(
  'bi20_optimized',
  'MATCH (p:Person) RETURN id(p) AS id',
  'MATCH (pA:Person)-[knows:KNOWS]->(pB:Person)
   WHERE knows.bi20_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target, knows.bi20_weight AS weight
   UNION ALL
   MATCH (pA:Person)<-[knows:KNOWS]-(pB:Person)
   WHERE knows.bi20_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target, knows.bi20_weight AS weight'
) YIELD graphName
WITH graphName
MATCH
  (company:Company {name: $company})<-[:WORK_AT]-(person1:Person),
  (person2:Person {id: $person2Id})
WHERE person1.id <> $person2Id
CALL gds.shortestPath.dijkstra.stream('bi20_optimized', {
  sourceNode: person1,
  targetNode: person2,
  relationshipWeightProperty: 'weight'
})
YIELD totalCost
WITH person1.id AS person1Id, totalCost AS totalWeight
ORDER BY totalWeight ASC
WITH collect({person1Id: person1Id, totalWeight: totalWeight}) AS results
UNWIND results AS result
WITH result.person1Id AS person1Id, result.totalWeight AS totalWeight, results
WHERE totalWeight = results[0].totalWeight
RETURN person1Id, totalWeight
ORDER BY person1Id ASC
LIMIT 20
