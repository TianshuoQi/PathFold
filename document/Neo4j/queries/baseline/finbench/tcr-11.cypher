MATCH path = (source:Person {id: $id})-[:guarantee*1..5]->(person:Person)
USING INDEX source:Person(id)
WHERE all(edge IN relationships(path)
          WHERE $start_time < edge.timestamp AND edge.timestamp < $end_time)
WITH DISTINCT person
MATCH (person)-[:apply]->(loan:Loan)
WITH DISTINCT loan
RETURN round(1000.0 * coalesce(sum(loan.loanAmount), 0.0)) / 1000 AS sumLoanAmount,
       count(loan) AS numLoans
