MATCH (person1:Person {id: $id1}), (person2:Person {id: $id2})
USING INDEX person1:Person(id)
USING INDEX person2:Person(id)
WITH person1, person2, id(person1) AS k1, id(person2) AS k2
CALL (k1, k2) {
  UNWIND $VTCR10_COUNT AS row
  WITH row WHERE row[0] = k1 OR row[0] = k2
  RETURN sum(CASE WHEN row[0] = k1 THEN row[1] ELSE 0 END) AS count1,
         sum(CASE WHEN row[0] = k2 THEN row[1] ELSE 0 END) AS count2
}
CALL (k1, k2) {
  UNWIND $VTCR10_PAIR AS row
  WITH row WHERE row[0] = k1 AND row[1] = k2
  RETURN sum(row[2]) AS sharedCount
}
WITH count1, count2,
     CASE WHEN person1.id = person2.id THEN count1 ELSE sharedCount END AS intersectionCount
WITH count1 + count2 - intersectionCount AS unionCount, intersectionCount
RETURN CASE WHEN unionCount = 0 THEN 0.0
            ELSE round(1000.0 * intersectionCount / unionCount) / 1000.0 END AS jaccardSimilarity
