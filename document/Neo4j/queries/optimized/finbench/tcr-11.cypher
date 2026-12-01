OPTIONAL MATCH (source:Person {id: $id})
USING INDEX source:Person(id)
RETURN round(1000.0 * coalesce(source.tcr11LoanAmount, 0.0)) / 1000
         AS sumLoanAmount,
       toInteger(coalesce(source.tcr11LoanCount, 0)) AS numLoans
