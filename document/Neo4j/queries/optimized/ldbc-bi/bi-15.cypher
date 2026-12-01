CALL gds.graph.drop('bi15', false)
YIELD graphName

WITH count(*) AS dummy

CALL gds.graph.project.cypher(
  'bi15',
  'MATCH (p:Person) RETURN id(p) AS id',
  'MATCH (pA:Person)-[cico_pair:KNOWS]-(pB:Person) WITH pA, pB, sum(cico_pair.windowInteractionSum) AS w RETURN
        id(pA) AS source,
        id(pB) AS target,
        1/(w+1) AS weight'
)
YIELD graphName

WITH count(*) AS dummy

CALL {
  MATCH (person1:Person {id: $person1Id}), (person2:Person {id: $person2Id})
  CALL gds.shortestPath.dijkstra.stream('bi15', {
    sourceNode: person1,
    targetNode: person2,
    relationshipWeightProperty: 'weight'
  })
  YIELD index, sourceNode, targetNode, totalCost, nodeIds, costs, path
  RETURN totalCost
  UNION ALL
  RETURN -1.0 AS totalCost
}
RETURN max(totalCost) AS totalCost
