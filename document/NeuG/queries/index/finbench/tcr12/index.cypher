ALTER TABLE Person DROP IF EXISTS loanAmount;
ALTER TABLE Person DROP IF EXISTS loanCount;
ALTER TABLE Person ADD loanAmount DOUBLE DEFAULT 0.0;
ALTER TABLE Person ADD loanCount INT64 DEFAULT 0;
FILL Person(loanAmount, loanCount) FROM (
  MATCH (person:Person)-[:PersonApplyLoan]->(loan:Loan)
  RETURN person.id, sum(loan.loanAmount), count(loan)
);
