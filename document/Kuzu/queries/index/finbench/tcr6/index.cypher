// Materialize qualifying transfer inputs on mid. Withdraw remains online.
DROP TABLE IF EXISTS FINBENCH_WITHDRAW_AGG;
DROP TABLE IF EXISTS FINBENCH_TCR6_AGG;
ALTER TABLE Account DROP IF EXISTS tcr6TransferInCount;
ALTER TABLE Account DROP IF EXISTS tcr6TransferInSum;
ALTER TABLE Account ADD tcr6TransferInCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr6TransferInSum DOUBLE DEFAULT 0.0;

MATCH (mid:Account)
SET mid.tcr6TransferInCount = 0,
    mid.tcr6TransferInSum = 0.0;

MATCH (:Account)-[incoming:AccountTransferAccount]->(mid:Account)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < incoming.timestamp
  AND incoming.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND incoming.amount > 0.0
WITH mid, count(incoming) AS inCount, sum(incoming.amount) AS inSum
SET mid.tcr6TransferInCount = inCount,
    mid.tcr6TransferInSum = inSum;
