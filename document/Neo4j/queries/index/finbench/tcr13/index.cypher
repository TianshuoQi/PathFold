// Account-pair transfer sums include Company ownership multiplicity.
// Person ownership, destination aggregation, rounding and ranking stay online.
MATCH ()-[r:FINBENCH_TCR13_TRANSFER_AGG]->()
CALL (r) { DELETE r } IN TRANSACTIONS OF 100000 ROWS;
MATCH (source:Account)-[edge:transfer]->(destination:Account)<-[:own]-(company:Company)
USING SCAN edge:transfer
USING JOIN ON destination
WHERE 1627020616747 < edge.timestamp AND edge.timestamp < 1669690342640
WITH source, destination, sum(edge.amount) AS transferAmount
CALL (source, destination, transferAmount) {
  CREATE (source)-[:FINBENCH_TCR13_TRANSFER_AGG {transferAmount: transferAmount}]->(destination)
} IN TRANSACTIONS OF 100000 ROWS;
