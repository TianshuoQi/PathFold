MATCH (mid:Account {id: $id})
OPTIONAL MATCH (src:Account)-[edge1:AccountTransferAccount|AccountWithdrawAccount]->(mid)
WHERE $start_time < edge1.timestamp AND edge1.timestamp < $end_time AND edge1.amount > $threshold
WITH mid, count(edge1) AS inCount, sum(edge1.amount) AS inAmount
OPTIONAL MATCH (mid)-[edge2:AccountTransferAccount|AccountWithdrawAccount]->(dst:Account)
WHERE $start_time < edge2.timestamp AND edge2.timestamp < $end_time AND edge2.amount > $threshold
WITH inCount, inAmount, count(edge2) AS outCount, sum(edge2.amount) AS outAmount
RETURN inCount * outCount AS numSrc,
       inCount * outCount AS numDst,
       round(1.0 * inAmount * outCount / (outAmount * inCount), 3) AS inOutRatio
