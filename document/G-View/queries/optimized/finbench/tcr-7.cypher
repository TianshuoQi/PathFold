OPTIONAL MATCH (account:Account {id: $id})
WITH id(account) AS key
CALL (key) {
  UNWIND $VTCR7_IN AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS inRow
}
CALL (key) {
  UNWIND $VTCR7_OUT AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS outRow
}
WITH coalesce(inRow[1], 0) AS inCount, coalesce(inRow[2], 0.0) AS inAmount,
     coalesce(outRow[1], 0) AS outCount, coalesce(outRow[2], 0.0) AS outAmount
RETURN inCount * outCount AS numSrc,
       inCount * outCount AS numDst,
       CASE
         WHEN inCount = 0 OR outCount = 0 THEN null
         ELSE round(1000.0 * inAmount * outCount / (outAmount * inCount)) / 1000
       END AS inOutRatio
