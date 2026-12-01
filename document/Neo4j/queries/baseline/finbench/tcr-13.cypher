MATCH (person:Person {id: $id})
   -[edge1:own]->(pAcc:Account)
   -[edge2:transfer]->(compAcc:Account)
  <-[edge3:own]-(company:Company)
USING INDEX person:Person(id)
WHERE $start_time < edge2.timestamp < $end_time
RETURN compAcc.id AS compAccountId,
       round(sum(edge2.amount) * 1000.0) / 1000.0 AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC, toInteger(compAccountId) ASC
