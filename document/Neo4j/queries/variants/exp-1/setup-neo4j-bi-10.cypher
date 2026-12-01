MATCH ()-[knows:KNOWS]->() SET knows.bi15_weight = 1.0;
MATCH (pA:Person)-[knows:KNOWS]->(pB:Person),
                  (pA)<-[:HAS_CREATOR]-(m1:Message)-[:REPLY_OF]-
                  (m2:Message)-[:HAS_CREATOR]->(pB),
                  (m1)-[:ROOT_POST]->(:Post)<-[:CONTAINER_OF]-(forum:Forum)
            WHERE forum.creationDate >= $startDate
              AND forum.creationDate <= $endDate
            WITH knows,
                 sum(CASE WHEN m1:Post OR m2:Post
                          THEN 1.0 ELSE 0.5 END) AS interactionWeight
            SET knows.bi15_weight = 1.0 / (interactionWeight + 1.0);

CALL gds.graph.drop('bi15_optimized', false);

    CALL gds.graph.project.cypher(
      'bi15_optimized',
      'MATCH (p:Person) RETURN id(p) AS id',
      'MATCH (pA:Person)-[knows:KNOWS]->(pB:Person)
       WHERE knows.bi15_weight IS NOT NULL
       RETURN id(pA) AS source, id(pB) AS target,
              knows.bi15_weight AS weight
       UNION ALL
       MATCH (pA:Person)<-[knows:KNOWS]-(pB:Person)
       WHERE knows.bi15_weight IS NOT NULL
       RETURN id(pA) AS source, id(pB) AS target,
              knows.bi15_weight AS weight'
    )
    YIELD graphName
    RETURN graphName
;
