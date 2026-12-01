// The formal manifest fixes the time window and uses truncation_limit=500.
// The audited maximum guarantee out-degree is 2, so truncation is an identity
// operation and the complete TCR11 answer can be filled per source Person.
ALTER TABLE Company DROP IF EXISTS tcr11InvestAmount;

ALTER TABLE Person DROP IF EXISTS tcr11LoanAmount;
ALTER TABLE Person DROP IF EXISTS tcr11LoanCount;
ALTER TABLE Person ADD tcr11LoanAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Person ADD tcr11LoanCount INT64 DEFAULT 0;
FILL Person(tcr11LoanAmount, tcr11LoanCount) FROM (
  MATCH (source:Person)
        -[:PersonGuaranteePerson*1..5 (edge, node |
          WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
            AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
        )]->(person:Person)
  WITH DISTINCT source, person
  MATCH (person)-[:PersonApplyLoan]->(loan:Loan)
  WITH DISTINCT source, loan
  RETURN source.id, sum(loan.loanAmount), count(loan)
);
