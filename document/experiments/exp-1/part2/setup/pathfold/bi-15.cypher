// BI15 PathFold: per parameter, precompute only each physical KNOWS weight.
// ROOT_POST is the shared root-post view built once by BI3 setup.
MATCH ()-[knows:KNOWS]->()
SET knows.bi15_weight = 1.0;

MATCH (personA:Person)-[knows:KNOWS]->(personB:Person),
      (personA)<-[:HAS_CREATOR]-(m1:Message)-[:REPLY_OF]-(m2:Message)-[:HAS_CREATOR]->(personB)
WITH knows,m1,m2
MATCH (m1)-[:ROOT_POST]->(post:Post)<-[:CONTAINER_OF]-(forum:Forum)
WHERE forum.creationDate >= $startDate AND forum.creationDate <= $endDate
WITH knows,sum(CASE WHEN m1:Post OR m2:Post THEN 1.0 ELSE 0.5 END) AS interactionWeight
SET knows.bi15_weight = 1.0/(interactionWeight+1.0);
