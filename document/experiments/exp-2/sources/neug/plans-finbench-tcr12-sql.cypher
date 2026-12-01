/* index_step: tcr12__001 */
/* access_mode: schema */
ALTER TABLE Person DROP IF EXISTS loanAmount;


/* index_step: tcr12__002 */
/* access_mode: schema */
ALTER TABLE Person DROP IF EXISTS loanCount;


/* index_step: tcr12__003 */
/* access_mode: schema */
ALTER TABLE Person ADD loanAmount DOUBLE DEFAULT 0.0;


/* index_step: tcr12__004 */
/* access_mode: schema */
ALTER TABLE Person ADD loanCount INT64 DEFAULT 0;


/* index_step: tcr12__005 */
/* access_mode: update */
FILL Person(loanAmount, loanCount) FROM (
  MATCH (person:Person)-[:PersonApplyLoan]->(loan:Loan)
  RETURN person.id, sum(loan.loanAmount), count(loan)
);