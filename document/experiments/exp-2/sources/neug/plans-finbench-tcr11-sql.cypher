MATCH (p:Person) SET p.tcr11LoanAmount = 0.0, p.tcr11LoanCount = 0;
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