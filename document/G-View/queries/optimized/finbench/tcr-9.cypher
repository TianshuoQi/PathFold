OPTIONAL MATCH (account:Account {id: $id})
WITH id(account) AS key
CALL (key) {
  UNWIND $VTCR9_LOAN AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS loan
}
CALL (key) {
  UNWIND $VTCR9_IN AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS inRow
}
CALL (key) {
  UNWIND $VTCR9_OUT AS row
  WITH row WHERE row[0] = key
  RETURN collect(row)[0] AS outRow
}
WITH coalesce(loan[1], 0) AS pairCount, coalesce(loan[2], 0.0) AS depositAmount, coalesce(loan[3], 0.0) AS repayAmount,
     coalesce(inRow[1], 0) AS inCount, coalesce(inRow[2], 0.0) AS inAmount,
     coalesce(outRow[1], 0) AS outCount, coalesce(outRow[2], 0.0) AS outAmount
RETURN CASE
         WHEN pairCount = 0 OR inCount = 0 OR outCount = 0 THEN null
         ELSE round(depositAmount / repayAmount, 3)
       END AS ratioRepay,
       CASE
         WHEN pairCount = 0 OR inCount = 0 OR outCount = 0 THEN null
         ELSE round((depositAmount * outCount) / (outAmount * pairCount), 3)
       END AS ratioOut,
       CASE
         WHEN pairCount = 0 OR inCount = 0 OR outCount = 0 THEN null
         ELSE round((inAmount * outCount) / (outAmount * inCount), 3)
       END AS ratioIn
