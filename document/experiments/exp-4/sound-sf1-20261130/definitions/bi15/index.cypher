ALTER TABLE KNOWS ADD IF NOT EXISTS windowInteractionSum DOUBLE DEFAULT 0.0;
// Reset missing groups outside timing before the one FILL for this window.
MATCH ()-[knows:KNOWS]->() SET knows.windowInteractionSum = 0.0;
FILL KNOWS(windowInteractionSum) FROM (
  MATCH (pA:PERSON)-[:KNOWS]->(pB:PERSON)
  WITH pA, pB
  MATCH (pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB)
  WITH pA, pB, m1, m2
  MATCH (m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(f:FORUM)
  WHERE f.creationDate >= TIMESTAMP('2012-11-06 00:00:00.000000') AND f.creationDate <= TIMESTAMP('2012-11-07 00:00:00.000000')
  RETURN pA.id, pB.id,
    sum(CASE WHEN label(m1) = 'POST' OR label(m2) = 'POST' THEN 1.0 ELSE 0.5 END)
);
