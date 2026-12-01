MATCH (source:Person {id: $id})
      -[:PersonGuaranteePerson*1..5 (edge, node |
        WHERE $start_time < edge.timestamp
          AND edge.timestamp < $end_time
      )]->(person:Person)
WITH DISTINCT person
MATCH (person)-[:PersonApplyLoan]->(loan:Loan)
WITH DISTINCT loan
RETURN round(sum(loan.loanAmount), 3) AS sumLoanAmount,
       count(loan) AS numLoans
