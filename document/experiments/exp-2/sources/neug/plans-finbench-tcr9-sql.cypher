/* index_step: tcr9__001 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9DepositAmount;


/* index_step: tcr9__002 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9RepayAmount;


/* index_step: tcr9__003 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9LoanPairCount;


/* index_step: tcr9__004 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9TransferInAmount;


/* index_step: tcr9__005 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9TransferInCount;


/* index_step: tcr9__006 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutAmount;


/* index_step: tcr9__007 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr9TransferOutCount;


/* index_step: tcr9__008 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9DepositAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr9__009 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9RepayAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr9__010 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9LoanPairCount INT64 DEFAULT 0;


/* index_step: tcr9__011 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9TransferInAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr9__012 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9TransferInCount INT64 DEFAULT 0;


/* index_step: tcr9__013 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9TransferOutAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr9__014 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr9TransferOutCount INT64 DEFAULT 0;


/* index_step: tcr9__015 */
/* access_mode: update */
/* parallel_index_task: tcr9__015 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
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


/* index_step: tcr9__016 */
/* access_mode: update */
/* parallel_index_task: tcr9__016 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Account(tcr9TransferInAmount, tcr9TransferInCount) FROM (
  MATCH (:Account)-[edge:AccountTransferAccount]->(account:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, sum(edge.amount), count(edge)
);


/* index_step: tcr9__017 */
/* access_mode: update */
/* parallel_index_task: tcr9__017 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Account(tcr9TransferOutAmount, tcr9TransferOutCount) FROM (
  MATCH (account:Account)-[edge:AccountTransferAccount]->(:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, sum(edge.amount), count(edge)
);