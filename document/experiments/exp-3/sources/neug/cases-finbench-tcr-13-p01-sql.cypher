MATCH (person:Person {id: $id})
   -[edge1:PersonOwnAccount]->(pAcc:Account)
   -[edge2:AccountTransferAccount]->(compAcc:Account)
  <-[edge3:CompanyOwnAccount]-(company:Company)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
RETURN compAcc.id AS compAccountId,
       round(sum(edge2.amount), 3) AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC, CAST(compAccountId AS INT64) ASC