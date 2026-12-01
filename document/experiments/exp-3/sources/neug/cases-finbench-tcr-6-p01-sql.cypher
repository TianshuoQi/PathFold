MATCH (src1:Account)-[edge1:AccountTransferAccount]->(mid:Account)
      -[edge2:AccountWithdrawAccount]->(dstCard:Account {id: $id, type: 'debit card'})
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp
  AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND edge1.amount > 0.0
  AND TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp
  AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND edge2.amount > 0.0
RETURN mid.id AS midId,
       sum(edge1.amount) AS sumEdge1Amount,
       sum(edge2.amount) AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC