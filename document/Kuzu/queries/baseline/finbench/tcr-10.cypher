MATCH (:Person {id: $id1})-[edge1:PersonInvestCompany]->(m1:Company)
WHERE $start_time < edge1.timestamp AND edge1.timestamp < $end_time
WITH count(DISTINCT m1) AS p1Count
MATCH (:Person {id: $id2})-[edge2:PersonInvestCompany]->(m2:Company)
WHERE $start_time < edge2.timestamp AND edge2.timestamp < $end_time
WITH p1Count, count(DISTINCT m2) AS p2Count
OPTIONAL MATCH (:Person {id: $id1})-[edge3:PersonInvestCompany]->(common:Company)
               <-[edge4:PersonInvestCompany]-(:Person {id: $id2})
WHERE $start_time < edge3.timestamp AND edge3.timestamp < $end_time
  AND $start_time < edge4.timestamp AND edge4.timestamp < $end_time
WITH p1Count, p2Count, count(DISTINCT common) AS intersectionCount
RETURN CASE
  WHEN p1Count + p2Count - intersectionCount = 0 THEN 0.0
  ELSE round(CAST(intersectionCount AS DOUBLE) / CAST(p1Count + p2Count - intersectionCount AS DOUBLE), 3)
END AS jaccardSimilarity
