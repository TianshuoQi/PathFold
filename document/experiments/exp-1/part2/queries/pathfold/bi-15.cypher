CALL {
  CALL gds.graph.drop('bi15_optimized', false) YIELD graphName
  RETURN count(*) AS droppedGraphs
}
CALL gds.graph.project.cypher(
  'bi15_optimized',
  'MATCH (p:Person) RETURN id(p) AS id',
  'MATCH (pA:Person)-[knows:KNOWS]->(pB:Person)
   WHERE knows.bi15_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target, knows.bi15_weight AS weight
   UNION ALL
   MATCH (pA:Person)<-[knows:KNOWS]-(pB:Person)
   WHERE knows.bi15_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target, knows.bi15_weight AS weight'
) YIELD graphName
WITH graphName
CALL {
  MATCH (person1:Person {id: $person1Id}), (person2:Person {id: $person2Id})
  CALL gds.shortestPath.dijkstra.stream('bi15_optimized', {
    sourceNode: person1,
    targetNode: person2,
    relationshipWeightProperty: 'weight'
  })
  YIELD totalCost
  RETURN totalCost
  UNION ALL
  RETURN -1.0 AS totalCost
}
RETURN max(totalCost) AS totalCost
