MATCH (account:Account)
CALL (account) {
  SET account.tcr9LoanPairCount = 0,
      account.tcr9DepositAmount = 0.0,
      account.tcr9RepayAmount = 0.0,
      account.tcr9TransferInCount = 0,
      account.tcr9TransferInAmount = 0.0,
      account.tcr9TransferOutCount = 0,
      account.tcr9TransferOutAmount = 0.0
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (account:Account)-[edge:transfer]->(:Account)
WHERE 1627020616747 < edge.timestamp
  AND edge.timestamp < 1669690342640
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
CALL (account, edgeCount, edgeAmount) {
  SET account.tcr9TransferOutCount = edgeCount,
      account.tcr9TransferOutAmount = edgeAmount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (:Account)-[edge:transfer]->(account:Account)
WHERE 1627020616747 < edge.timestamp
  AND edge.timestamp < 1669690342640
  AND edge.amount > 0.0
WITH account, count(edge) AS edgeCount, sum(edge.amount) AS edgeAmount
CALL (account, edgeCount, edgeAmount) {
  SET account.tcr9TransferInCount = edgeCount,
      account.tcr9TransferInAmount = edgeAmount
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (loan:Loan)-[deposit:deposit]->(account:Account)-[repay:repay]->(loan)
WHERE 1627020616747 < deposit.timestamp
  AND deposit.timestamp < 1669690342640
  AND deposit.amount > 0.0
  AND 1627020616747 < repay.timestamp
  AND repay.timestamp < 1669690342640
  AND repay.amount > 0.0
  AND 0.0 * repay.amount < deposit.amount
  AND deposit.amount < 1000000000.0 * repay.amount
WITH account, count(*) AS pairCount,
     sum(deposit.amount) AS depositAmount,
     sum(repay.amount) AS repayAmount
CALL (account, pairCount, depositAmount, repayAmount) {
  SET account.tcr9LoanPairCount = pairCount,
      account.tcr9DepositAmount = depositAmount,
      account.tcr9RepayAmount = repayAmount
} IN TRANSACTIONS OF 10000 ROWS;
