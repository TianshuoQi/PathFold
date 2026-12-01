OPTIONAL MATCH (account:Account {id: $id})
OPTIONAL MATCH (loan:Loan)-[deposit:LoanDepositAccount]->(account)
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
WITH account, sum(deposit.amount) AS depositAmount,
     sum(repay.amount) AS repayAmount, count(deposit) AS loanPairCount
OPTIONAL MATCH (:Account)-[incoming:AccountTransferAccount]->(account)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < incoming.timestamp
  AND incoming.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND incoming.amount > 0.0
WITH account, depositAmount, repayAmount, loanPairCount,
     sum(incoming.amount) AS transferInAmount, count(incoming) AS transferInCount
OPTIONAL MATCH (account)-[outgoing:AccountTransferAccount]->(:Account)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < outgoing.timestamp
  AND outgoing.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  AND outgoing.amount > 0.0
WITH depositAmount, repayAmount, loanPairCount, transferInAmount, transferInCount,
     sum(outgoing.amount) AS transferOutAmount, count(outgoing) AS transferOutCount
RETURN CASE WHEN loanPairCount = 0 OR transferInCount = 0 OR transferOutCount = 0
            THEN null ELSE round(1.0 * depositAmount / repayAmount, 3)
       END AS ratioRepay,
       CASE WHEN loanPairCount = 0 OR transferInCount = 0 OR transferOutCount = 0
            THEN null ELSE round(1.0 * depositAmount * transferOutCount /
                                 (transferOutAmount * loanPairCount), 3)
       END AS ratioOut,
       CASE WHEN loanPairCount = 0 OR transferInCount = 0 OR transferOutCount = 0
            THEN null ELSE round(1.0 * transferInAmount * transferOutCount /
                                 (transferOutAmount * transferInCount), 3)
       END AS ratioIn
LIMIT 500
