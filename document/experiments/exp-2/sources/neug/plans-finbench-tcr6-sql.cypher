/* index_step: tcr6__001 */
/* access_mode: schema */
DROP TABLE IF EXISTS FINBENCH_WITHDRAW_AGG;


/* index_step: tcr6__002 */
/* access_mode: schema */
DROP TABLE IF EXISTS FINBENCH_TCR6_AGG;


/* index_step: tcr6__003 */
/* access_mode: schema */
CREATE REL TABLE FINBENCH_TCR6_AGG(
  FROM Account TO Account,
  inCount INT64,
  inSum DOUBLE,
  outCount INT64,
  outSum DOUBLE
);


/* index_step: tcr6__004 */
/* access_mode: update */
FILL FINBENCH_TCR6_AGG() FROM (
  MATCH (source:Account)-[incoming:AccountTransferAccount]->(mid:Account)
        -[outgoing:AccountWithdrawAccount]->(destination:Account {type: 'debit card'})
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < incoming.timestamp
    AND incoming.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND incoming.amount > 0.0
    AND TIMESTAMP('2021-07-23 06:10:16.747') < outgoing.timestamp
    AND outgoing.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND outgoing.amount > 0.0
  RETURN mid.id, destination.id,
         count(incoming) AS inCount, sum(incoming.amount) AS inSum,
         count(outgoing) AS outCount, sum(outgoing.amount) AS outSum
);