/* index_step: tcr7__001 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr7InCount;


/* index_step: tcr7__002 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr7InAmount;


/* index_step: tcr7__003 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr7OutCount;


/* index_step: tcr7__004 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tcr7OutAmount;


/* index_step: tcr7__005 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr7InCount INT64 DEFAULT 0;


/* index_step: tcr7__006 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr7InAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr7__007 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr7OutCount INT64 DEFAULT 0;


/* index_step: tcr7__008 */
/* access_mode: schema */
ALTER TABLE Account ADD tcr7OutAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr7__009 */
/* access_mode: update */
/* parallel_index_task: tcr7__009 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Account(tcr7InCount, tcr7InAmount) FROM (
  MATCH (:Account)-[edge:AccountTransferAccount|AccountWithdrawAccount]
        ->(account:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, count(edge), sum(edge.amount)
);


/* index_step: tcr7__010 */
/* access_mode: update */
/* parallel_index_task: tcr7__010 */
/* parallel_index_threads: 64 */
/* parallel_index_memory_reservation_gib: 8 */
FILL Account(tcr7OutCount, tcr7OutAmount) FROM (
  MATCH (account:Account)
        -[edge:AccountTransferAccount|AccountWithdrawAccount]->(:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN account.id, count(edge), sum(edge.amount)
);