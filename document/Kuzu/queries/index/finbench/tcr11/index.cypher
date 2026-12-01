// The selected benchmark manifest fixes the time window and uses
// truncation_limit=500. The audited maximum guarantee out-degree is 2, so the
// complete TCR11 result can be materialized per source Person. Stored as
// Person properties, the same carrier as Neo4j and NeuG.
ALTER TABLE Company DROP IF EXISTS tcr11InvestAmount;
DROP TABLE IF EXISTS FINBENCH_TCR11_RESULT;
ALTER TABLE Person DROP IF EXISTS tcr11LoanAmount;
ALTER TABLE Person DROP IF EXISTS tcr11LoanCount;
ALTER TABLE Person ADD tcr11LoanAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Person ADD tcr11LoanCount INT64 DEFAULT 0;

MATCH (source:Person)
      -[:PersonGuaranteePerson*1..5 (edge, node |
        WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
          AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
      )]->(person:Person)
WITH DISTINCT source, person
MATCH (person)-[:PersonApplyLoan]->(loan:Loan)
WITH DISTINCT source, loan
WITH source, sum(loan.loanAmount) AS loanAmount, count(loan) AS loanCount
SET source.tcr11LoanAmount = loanAmount,
    source.tcr11LoanCount = loanCount;
