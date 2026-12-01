CALL gds.graph.drop('bi20_gview', false) YIELD graphName
WITH count(*) AS dummy
CALL gds.graph.project.cypher(
 'bi20_gview',
 'MATCH (p:Person) RETURN id(p) AS id',
 'UNWIND $weights AS row
  MATCH (a:Person)-[k:KNOWS]->(b:Person) WHERE id(k)=row[0]
  UNWIND [{source:id(a),target:id(b)},{source:id(b),target:id(a)}] AS edge
  RETURN edge.source AS source,edge.target AS target,row[1] AS weight',
 {parameters:{weights:$VBI20_WEIGHT}}
) YIELD graphName
WITH count(*) AS dummy

MATCH
  (company:Company {name: $company})<-[:WORK_AT]-(person1:Person),
  (person2:Person {id: $person2Id})
WHERE person1.id <> $person2Id
CALL gds.shortestPath.dijkstra.stream('bi20_gview', {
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
