/* index_step: tsr2__001 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferOutAmount;


/* index_step: tsr2__002 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferOutMax;


/* index_step: tsr2__003 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferOutCount;


/* index_step: tsr2__004 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferInAmount;


/* index_step: tsr2__005 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferInMax;


/* index_step: tsr2__006 */
/* access_mode: schema */
ALTER TABLE Account DROP IF EXISTS tsr2TransferInCount;


/* index_step: tsr2__007 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferOutAmount DOUBLE;


/* index_step: tsr2__008 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferOutMax DOUBLE;


/* index_step: tsr2__009 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferOutCount INT64 DEFAULT 0;


/* index_step: tsr2__010 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferInAmount DOUBLE;


/* index_step: tsr2__011 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferInMax DOUBLE;


/* index_step: tsr2__012 */
/* access_mode: schema */
ALTER TABLE Account ADD tsr2TransferInCount INT64 DEFAULT 0;


/* index_step: tsr2__013 */
/* access_mode: update */
FILL Account(tsr2TransferOutAmount, tsr2TransferOutMax, tsr2TransferOutCount) FROM (
  MATCH (src:Account)-[edge1:AccountTransferAccount]->(dst1:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge1.timestamp
    AND edge1.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  RETURN src.id, sum(edge1.amount), max(edge1.amount), count(edge1)
);


/* index_step: tsr2__014 */
/* access_mode: update */
FILL Account(tsr2TransferInAmount, tsr2TransferInMax, tsr2TransferInCount) FROM (
  MATCH (src:Account)<-[edge2:AccountTransferAccount]-(dst2:Account)
  WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge2.timestamp
    AND edge2.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
  RETURN src.id, sum(edge2.amount), max(edge2.amount), count(edge2)
);