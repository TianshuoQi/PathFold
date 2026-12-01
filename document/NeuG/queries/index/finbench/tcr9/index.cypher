ALTER TABLE Account DROP IF EXISTS tcr9DepositAmount;
ALTER TABLE Account DROP IF EXISTS tcr9RepayAmount;
ALTER TABLE Account DROP IF EXISTS tcr9LoanPairCount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferInAmount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferInCount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutAmount;
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutCount;
ALTER TABLE Account ADD tcr9DepositAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9RepayAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9LoanPairCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr9TransferInAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9TransferInCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr9TransferOutAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr9TransferOutCount INT64 DEFAULT 0;
// The three aggregates are independent, matching the seven Kuzu Account fields.
FILL Account(tcr9DepositAmount, tcr9RepayAmount, tcr9LoanPairCount) FROM (
  MATCH (loan:Loan)-[deposit:LoanDepositAccount]->(account:Account)
        -[repay:AccountRepayLoan]->(loan)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < deposit.timestamp
    AND deposit.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND deposit.amount > 0.0
    AND TIMESTAMP('2021-07-23 06:10:16.747') < repay.timestamp
    AND repay.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND repay.amount > 0.0
    AND repay.amount <> 0.0
    AND 0.0 * repay.amount < deposit.amount
    AND deposit.amount < 1000000000.0 * repay.amount
  RETURN account.id, sum(deposit.amount), sum(repay.amount), count(deposit)
);
FILL Account(tcr9TransferInAmount, tcr9TransferInCount) FROM (
  MATCH (:Account)-[edge:AccountTransferAccount]->(account:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, sum(edge.amount), count(edge)
);
FILL Account(tcr9TransferOutAmount, tcr9TransferOutCount) FROM (
  MATCH (account:Account)-[edge:AccountTransferAccount]->(:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, sum(edge.amount), count(edge)
);
