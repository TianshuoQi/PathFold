// Account-pair transfer sums include Company ownership multiplicity.
// Person ownership, destination aggregation, rounding and ranking stay online.
DROP TABLE IF EXISTS FINBENCH_TCR13_TRANSFER_AGG;
CREATE REL TABLE FINBENCH_TCR13_TRANSFER_AGG(FROM Account TO Account, transferAmount DOUBLE);
FILL FINBENCH_TCR13_TRANSFER_AGG() FROM (
MATCH (source:Account)-[edge:AccountTransferAccount]->(destination:Account)<-[:CompanyOwnAccount]-(company:Company)
WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
RETURN source.id, destination.id, sum(edge.amount) AS transferAmount
);
