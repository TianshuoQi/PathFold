MATCH (account:Account {id: $id})
OPTIONAL MATCH (:Account)-[edge1:AccountTransferAccount|AccountWithdrawAccount]
      ->(account)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp
  AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND edge1.amount > 0.0
WITH account, count(edge1) AS inCount, sum(edge1.amount) AS inAmount
OPTIONAL MATCH (account)-[edge2:AccountTransferAccount|AccountWithdrawAccount]->(:Account)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp
  AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND edge2.amount > 0.0
WITH inCount, inAmount, count(edge2) AS outCount, sum(edge2.amount) AS outAmount
RETURN inCount * outCount AS numSrc,
       inCount * outCount AS numDst,
       CASE WHEN inCount = 0 OR outCount = 0 THEN null
            ELSE round(1.0 * inAmount * outCount / (outAmount * inCount), 3)
       END AS inOutRatio