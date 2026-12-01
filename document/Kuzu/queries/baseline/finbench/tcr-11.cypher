MATCH (source:Person {id: $id})
      -[:PersonGuaranteePerson*1..5 (edge, node |
        WHERE CAST('2021-07-23 06:10:16.747' AS TIMESTAMP) < edge.timestamp
          AND edge.timestamp < CAST('2022-11-29 02:52:22.640' AS TIMESTAMP)
      )]->(person:Person)
WITH DISTINCT person
MATCH (person)-[:PersonApplyLoan]->(loan:Loan)
WITH DISTINCT loan
RETURN round(coalesce(sum(loan.loanAmount), 0.0), 3) AS sumLoanAmount,
       count(loan) AS numLoans
