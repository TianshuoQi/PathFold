// Fixed SF1 window and threshold shared by all selected FinBench parameter rows.

ALTER TABLE Account DROP IF EXISTS tcr7InCount;
ALTER TABLE Account DROP IF EXISTS tcr7InAmount;
ALTER TABLE Account DROP IF EXISTS tcr7OutCount;
ALTER TABLE Account DROP IF EXISTS tcr7OutAmount;
ALTER TABLE Account ADD tcr7InCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr7InAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr7OutCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr7OutAmount DOUBLE DEFAULT 0.0;

MATCH (account:Account)
SET account.tcr7InCount = 0,
    account.tcr7InAmount = 0.0,
    account.tcr7OutCount = 0,
    account.tcr7OutAmount = 0.0;

MATCH (:Account)-[edge:AccountTransferAccount|AccountWithdrawAccount]->(account:Account)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
  AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
SET account.tcr7InCount = edgeCount,
    account.tcr7InAmount = edgeAmount;

MATCH (account:Account)-[edge:AccountTransferAccount|AccountWithdrawAccount]->(:Account)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
  AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
SET account.tcr7OutCount = edgeCount,
    account.tcr7OutAmount = edgeAmount;
