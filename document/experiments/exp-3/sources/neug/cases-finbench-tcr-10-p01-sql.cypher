MATCH (person1:Person {id: $id1})-[edge:PersonInvestCompany]->(company:Company)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
  AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
WITH person1, count(DISTINCT company) AS count1
MATCH (person2:Person {id: $id2})-[edge:PersonInvestCompany]->(company:Company)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
  AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
WITH person1, person2, count1, count(DISTINCT company) AS count2
OPTIONAL MATCH (person1)-[edge1:PersonInvestCompany]->(shared:Company)
               <-[edge2:PersonInvestCompany]-(person2)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp
  AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp
  AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
WITH count1, count2, count(DISTINCT shared) AS intersectionCount
WITH count1 + count2 - intersectionCount AS unionCount, intersectionCount
RETURN CASE
         WHEN unionCount = 0 THEN 0.0
         ELSE round(1.0 * intersectionCount / unionCount, 3)
       END AS jaccardSimilarity