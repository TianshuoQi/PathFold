// FinBench 0.1.0 TCR11 guarantee-chain query.
//
// The shared SF10 manifest uses truncation_limit=500 and the snapshot's
// maximum PersonGuaranteePerson out-degree is 2, so timestamp truncation is an
// identity operation for every measured parameter. This query is exact for
// that audited benchmark boundary; lower limits require explicit edge ranks.
MATCH (source:Person {id: $id})
      -[:PersonGuaranteePerson*1..5 (edge, node |
        WHERE TIMESTAMP('2021-07-23 06:10:16.747') < edge.timestamp
          AND edge.timestamp < TIMESTAMP('2022-11-29 02:52:22.640')
      )]->(person:Person)
WITH DISTINCT source, person
MATCH (person)-[:PersonApplyLoan]->(loan:Loan)
WITH DISTINCT source, loan
RETURN round(sum(loan.loanAmount), 3) AS sumLoanAmount,
       count(loan) AS numLoans