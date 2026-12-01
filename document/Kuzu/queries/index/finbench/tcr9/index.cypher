// Fixed SF1 window and threshold shared by all selected FinBench parameter rows.

ALTER TABLE Account DROP IF EXISTS tcr9LoanPairCount;
ALTER TABLE Account DROP IF EXISTS tcr9DepositAmount;
ALTER TABLE Account DROP IF EXISTS tcr9RepayAmount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferInCount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferInAmount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutCount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutAmount;
ALTER TABLE Account ADD tcr9LoanPairCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr9DepositAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9RepayAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9TransferInCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr9TransferInAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9TransferOutCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr9TransferOutAmount DOUBLE DEFAULT 0.0;

MATCH (account:Account)
SET account.tcr9LoanPairCount = 0,
    account.tcr9DepositAmount = 0.0,
    account.tcr9RepayAmount = 0.0,
    account.tcr9TransferInCount = 0,
    account.tcr9TransferInAmount = 0.0,
    account.tcr9TransferOutCount = 0,
    account.tcr9TransferOutAmount = 0.0;

MATCH (account:Account)-[edge:AccountTransferAccount]->(:Account)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
  AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
SET account.tcr9TransferOutCount = edgeCount,
    account.tcr9TransferOutAmount = edgeAmount;

MATCH (:Account)-[edge:AccountTransferAccount]->(account:Account)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
  AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
SET account.tcr9TransferInCount = edgeCount,
    account.tcr9TransferInAmount = edgeAmount;

MATCH (loan:Loan)-[deposit:LoanDepositAccount]->(account:Account)
      -[repay:AccountRepayLoan]->(loan)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < deposit.timestamp
  AND deposit.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND deposit.amount > 0.0
  AND CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < repay.timestamp
  AND repay.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
  AND repay.amount > 0.0
  AND repay.amount <> 0.0
  AND 0.0 * repay.amount < deposit.amount
  AND deposit.amount < 1000000000.0 * repay.amount
WITH account,
     count(*) AS pairCount,
     sum(deposit.amount) AS depositAmount,
     sum(repay.amount) AS repayAmount
SET account.tcr9LoanPairCount = pairCount,
    account.tcr9DepositAmount = depositAmount,
    account.tcr9RepayAmount = repayAmount;
