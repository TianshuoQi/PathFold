/* index_step: tsr4__001 */
/* access_mode: schema */
DROP TABLE IF EXISTS FINBENCH_TRANSFER_AGG;


/* index_step: tsr4__002 */
/* access_mode: schema */
CREATE REL TABLE FINBENCH_TRANSFER_AGG(
  FROM Account TO Account,
  transferCount INT64,
  transferAmount DOUBLE
);


/* index_step: tsr4__003 */
/* access_mode: update */
FILL FINBENCH_TRANSFER_AGG() FROM (
  MATCH (source:Account)-[edge:AccountTransferAccount]->(destination:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
    AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge.amount > 0.0
  RETURN source.id, destination.id,
         count(edge) AS transferCount, sum(edge.amount) AS transferAmount
);