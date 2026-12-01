FILL KNOWS({}) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH
    (pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB),
    (m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(forum:FORUM)
  WHERE forum.creationDate >= TIMESTAMP('{}')
    AND forum.creationDate <= TIMESTAMP('{}')
  WITH pA, pB,
    sum(CASE WHEN label(m1) = 'POST' OR label(m2) = 'POST'
      THEN 1.0 ELSE 0.5 END) AS interactionWeight
  RETURN pA.id, pB.id, 1.0 / (interactionWeight + 1.0)
);
