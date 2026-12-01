CREATE REL TABLE IF NOT EXISTS BI15_WINDOW_SUM(FROM PERSON TO PERSON, interactionSum DOUBLE);
FILL BI15_WINDOW_SUM() FROM (
  MATCH (pA:PERSON)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB:PERSON)
  WITH pA, pB, m1, m2
  MATCH (m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(forum:FORUM)
  WHERE forum.creationDate >= $startDate AND forum.creationDate <= $endDate
  RETURN pA.id, pB.id,
    sum(CASE WHEN label(m1) = 'POST' OR label(m2) = 'POST' THEN 1.0 ELSE 0.5 END)
);
