// Account-pair transfer sums include Company ownership multiplicity.
// Person ownership, destination aggregation, rounding and ranking stay online.
DROP TABLE IF EXISTS FINBENCH_TCR13_TRANSFER_AGG;
CREATE REL TABLE FINBENCH_TCR13_TRANSFER_AGG(FROM Account TO Account, transferAmount DOUBLE);
MATCH (source:Account)-[edge:AccountTransferAccount]->(destination:Account)<-[:CompanyOwnAccount]-(company:Company)
WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
WITH source, destination, sum(edge.amount) AS transferAmount
CREATE (source)-[:FINBENCH_TCR13_TRANSFER_AGG {transferAmount: transferAmount}]->(destination);
