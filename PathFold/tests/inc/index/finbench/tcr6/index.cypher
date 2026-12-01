// Materialize qualifying transfer inputs on mid. Withdraw remains online.
DROP TABLE IF EXISTS FINBENCH_WITHDRAW_AGG;
DROP TABLE IF EXISTS FINBENCH_TCR6_AGG;
ALTER TABLE Account DROP IF EXISTS tcr6TransferInCount;
ALTER TABLE Account DROP IF EXISTS tcr6TransferInSum;
ALTER TABLE Account ADD tcr6TransferInCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr6TransferInSum DOUBLE DEFAULT 0.0;
FILL Account(tcr6TransferInCount, tcr6TransferInSum) FROM (
  MATCH (:Account)-[incoming:AccountTransferAccount]->(mid:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < incoming.timestamp
    AND incoming.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND incoming.amount > 0.0
  RETURN mid.id, count(incoming), sum(incoming.amount)
);
