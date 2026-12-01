// Materialize qualifying transfer inputs on mid. Withdraw remains online.
MATCH (mid:Account)
CALL (mid) {
  SET mid.tcr6TransferInCount = 0,
      mid.tcr6TransferInSum = 0.0
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (:Account)-[incoming:transfer]->(mid:Account)
WHERE 1627020616747 < incoming.timestamp
  AND incoming.timestamp < 1669690342640
  AND incoming.amount > 0.0
WITH mid, count(incoming) AS inCount, sum(incoming.amount) AS inSum
CALL (mid, inCount, inSum) {
  SET mid.tcr6TransferInCount = inCount,
      mid.tcr6TransferInSum = inSum
} IN TRANSACTIONS OF 10000 ROWS;
