MATCH ()-[knows:KNOWS]->()
REMOVE knows.weight_bi19;

MATCH (pA:Person)-[knows:KNOWS]->(pB:Person),
      (pA)<-[:HAS_CREATOR]-(m1:Message)-[:REPLY_OF]-
      (m2:Message)-[:HAS_CREATOR]->(pB)
WITH knows, round(40.0 - sqrt(toFloat(count(m1))), 0) AS score
SET knows.weight_bi19 = CASE WHEN score > 1.0 THEN score ELSE 1.0 END;

CALL gds.graph.drop('bi19_optimized', false);
CALL gds.graph.project.cypher(
  'bi19_optimized',
  'MATCH (p:Person) RETURN id(p) AS id',
  'MATCH (pA:Person)-[knows:KNOWS]->(pB:Person)
   WHERE knows.weight_bi19 IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target,
          knows.weight_bi19 AS weight
   UNION ALL
   MATCH (pA:Person)<-[knows:KNOWS]-(pB:Person)
   WHERE knows.weight_bi19 IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target,
          knows.weight_bi19 AS weight'
)
YIELD graphName, nodeCount, relationshipCount
RETURN graphName, nodeCount, relationshipCount;
