OPTIONAL MATCH (source:Person {id: $id})
USING INDEX source:Person(id)
WITH id(source) AS key
CALL (key) {
  UNWIND $VTCR11 AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS hit
}
RETURN round(1000.0 * coalesce(hit[1], 0.0)) / 1000
         AS sumLoanAmount,
       toInteger(coalesce(hit[2], 0)) AS numLoans
