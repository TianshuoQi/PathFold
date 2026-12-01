CALL gds.graph.drop('bi15_gview', false) YIELD graphName
WITH count(*) AS dummy
CALL gds.graph.project.cypher(
  'bi15_gview',
  'MATCH (p:Person) RETURN id(p) AS id',
  'UNWIND $weights AS row
   MATCH (a:Person)-[k:KNOWS]->(b:Person) WHERE id(k)=row[0]
   UNWIND [{source:id(a),target:id(b)},{source:id(b),target:id(a)}] AS edge
   RETURN edge.source AS source,edge.target AS target,row[1] AS weight',
  {parameters:{weights:$VBI15_WEIGHT}}
) YIELD graphName
WITH count(*) AS dummy
CALL {
  MATCH (person1:Person {id:$person1Id}), (person2:Person {id:$person2Id})
  CALL gds.shortestPath.dijkstra.stream('bi15_gview', {
    sourceNode:person1,targetNode:person2,relationshipWeightProperty:'weight'
  }) YIELD totalCost
  RETURN totalCost
  UNION ALL
  RETURN -1.0 AS totalCost
}
RETURN max(totalCost) AS totalCost
