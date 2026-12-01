OPTIONAL MATCH (source:Person {id: $id})
RETURN round(coalesce(source.tcr11LoanAmount, 0.0), 3) AS sumLoanAmount,
       CAST(coalesce(source.tcr11LoanCount, 0) AS INT64) AS numLoans
