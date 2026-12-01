MATCH (person1:Person {id: $id1}), (person2:Person {id: $id2})
USING INDEX person1:Person(id)
USING INDEX person2:Person(id)
CALL (person1) {
  OPTIONAL MATCH (person1)-[investment1:invest]->(company1:Company)
  WHERE $start_time < investment1.timestamp
    AND investment1.timestamp < $end_time
  RETURN collect(DISTINCT company1.id) AS companies1
}
CALL (person2) {
  OPTIONAL MATCH (person2)-[investment2:invest]->(company2:Company)
  WHERE $start_time < investment2.timestamp
    AND investment2.timestamp < $end_time
  RETURN collect(DISTINCT company2.id) AS companies2
}
WITH companies1,
     companies2,
     [companyId IN companies1 WHERE companyId IN companies2] AS intersection
WITH size(intersection) AS intersectionSize,
     size(companies1) + size(companies2) - size(intersection) AS unionSize
RETURN CASE
         WHEN unionSize = 0 THEN 0.0
         ELSE round(1000.0 * intersectionSize / unionSize) / 1000
       END AS jaccardSimilarity
