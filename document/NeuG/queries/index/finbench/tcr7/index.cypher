ALTER TABLE Account DROP IF EXISTS tcr7InCount;
ALTER TABLE Account DROP IF EXISTS tcr7InAmount;
ALTER TABLE Account DROP IF EXISTS tcr7OutCount;
ALTER TABLE Account DROP IF EXISTS tcr7OutAmount;
ALTER TABLE Account ADD tcr7InCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr7InAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Account ADD tcr7OutCount INT64 DEFAULT 0;
ALTER TABLE Account ADD tcr7OutAmount DOUBLE DEFAULT 0.0;
FILL Account(tcr7InCount, tcr7InAmount) FROM (
  MATCH (:Account)-[edge:AccountTransferAccount|AccountWithdrawAccount]
        ->(account:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, count(edge), sum(edge.amount)
);
FILL Account(tcr7OutCount, tcr7OutAmount) FROM (
  MATCH (account:Account)
        -[edge:AccountTransferAccount|AccountWithdrawAccount]->(:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, count(edge), sum(edge.amount)
);
