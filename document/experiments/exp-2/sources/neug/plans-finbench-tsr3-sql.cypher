/* index_step: tsr3__001 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr3TransferInCount;


/* index_step: tsr3__002 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr3BlockedTransferInCount;


/* index_step: tsr3__003 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr3TransferInCount INT64 DEFAULT 0;


/* index_step: tsr3__004 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr3BlockedTransferInCount INT64 DEFAULT 0;


/* index_step: tsr3__005 */
/* access_mode: update */
FILL Account(tsr3TransferInCount) FROM (
  MATCH (src:Account)-[edge2:AccountTransferAccount]->(dst:Account)
  RETURN dst.id, count(edge2)
);


/* index_step: tsr3__006 */
/* access_mode: update */
FILL Account(tsr3BlockedTransferInCount) FROM (
  MATCH (blockedSrc:Account {isBlocked: true})
        -[edge1:AccountTransferAccount]->(dst:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp
    AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
    AND edge1.amount > 0.0
  RETURN dst.id, count(edge1)
);