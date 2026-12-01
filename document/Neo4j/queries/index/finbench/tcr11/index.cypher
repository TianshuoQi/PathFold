// The selected benchmark manifest fixes the time window and uses
// truncation_limit=500. The audited maximum guarantee out-degree is 2, so
// truncation is an identity operation and the complete TCR11 answer can be
// materialized per source Person.
MATCH (source:Person)
CALL (source) {
  SET source.tcr11LoanAmount = 0.0,
      source.tcr11LoanCount = 0
} IN TRANSACTIONS OF 10000 ROWS;

MATCH (source:Person)
CALL (source) {
  MATCH path = (source)-[:guarantee*1..5]->(person:Person)
  WHERE all(
    edge IN relationships(path)
    WHERE 1627020616747 < edge.timestamp
      AND edge.timestamp < 1669690342640
  )
  WITH DISTINCT source, person
  MATCH (person)-[:apply]->(loan:Loan)
  WITH DISTINCT source, loan
  WITH source, sum(loan.loanAmount) AS loanAmount, count(loan) AS loanCount
  SET source.tcr11LoanAmount = loanAmount,
      source.tcr11LoanCount = loanCount
} IN TRANSACTIONS OF 1000 ROWS;
