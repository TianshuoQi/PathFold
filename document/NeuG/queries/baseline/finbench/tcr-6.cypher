MATCH (mid:Account)-[outgoing:AccountWithdrawAccount]->(destination:Account {id: $id, type: 'debit card'})
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < outgoing.timestamp
  AND outgoing.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND outgoing.amount > 0.0
WITH mid, count(outgoing) AS outCount, sum(outgoing.amount) AS outSum
MATCH (:Account)-[incoming:AccountTransferAccount]->(mid)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < incoming.timestamp
  AND incoming.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND incoming.amount > 0.0
WITH mid, outCount, outSum, count(incoming) AS inCount, sum(incoming.amount) AS inSum
RETURN mid.id AS midId,
       inSum * outCount AS sumEdge1Amount,
       inCount * outSum AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC
