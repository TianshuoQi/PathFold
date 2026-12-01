MATCH (person1:Person {id: $id1}), (person2:Person {id: $id2})
OPTIONAL MATCH (person1)-[intersection:FINBENCH_TCR10_INTERSECTION]->(person2)
WITH person1.tcr10InvestCompanyCount AS count1, person2.tcr10InvestCompanyCount AS count2,
     CASE WHEN person1.id = person2.id THEN person1.tcr10InvestCompanyCount
          ELSE coalesce(intersection.sharedCompanyCount, 0) END AS intersectionCount
WITH count1 + count2 - intersectionCount AS unionCount, intersectionCount
RETURN CASE WHEN unionCount = 0 THEN 0.0
            ELSE round(1.0 * intersectionCount / unionCount, 3) END AS jaccardSimilarity
