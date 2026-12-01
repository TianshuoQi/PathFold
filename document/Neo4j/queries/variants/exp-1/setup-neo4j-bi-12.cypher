MATCH ()-[knows:KNOWS]->()
REMOVE knows.bi20_weight;

MATCH (personA:Person)-[knows:KNOWS]->(personB:Person),
      (personA)-[saA:STUDY_AT]->(university:University)
      <-[saB:STUDY_AT]-(personB)
WITH knows, min(abs(saA.classYear - saB.classYear)) + 1 AS weight
SET knows.bi20_weight = toFloat(weight);

CALL gds.graph.drop('bi20_optimized', false);
CALL gds.graph.project.cypher(
  'bi20_optimized',
  'MATCH (p:Person) RETURN id(p) AS id',
  'MATCH (pA:Person)-[knows:KNOWS]->(pB:Person)
   WHERE knows.bi20_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target,
          knows.bi20_weight AS weight
   UNION ALL
   MATCH (pA:Person)<-[knows:KNOWS]-(pB:Person)
   WHERE knows.bi20_weight IS NOT NULL
   RETURN id(pA) AS source, id(pB) AS target,
          knows.bi20_weight AS weight'
)
YIELD graphName, nodeCount, relationshipCount
RETURN graphName, nodeCount, relationshipCount;
