MATCH (mid:Account)-[outgoing:withdraw]->(destination:Account {id: $id, type: 'debit card'})
WHERE $start_time < outgoing.timestamp
  AND outgoing.timestamp < $end_time
  AND outgoing.amount > $threshold2
WITH mid, count(outgoing) AS outCount, sum(outgoing.amount) AS outSum
WITH collect([mid, outCount, outSum]) AS mids
CALL (mids) {
  WITH [m IN mids | id(m[0])] AS keys
  UNWIND $VTCR6 AS row
  WITH keys, row WHERE row[0] IN keys
  RETURN apoc.map.fromPairs(collect([toString(row[0]), row])) AS stats
}
UNWIND mids AS m
WITH m[0] AS mid, m[1] AS outCount, m[2] AS outSum, stats[toString(id(m[0]))] AS s
WHERE s IS NOT NULL AND s[1] > 0
RETURN mid.id AS midId,
       s[2] * outCount AS sumEdge1Amount,
       s[1] * outSum AS sumEdge2Amount
ORDER BY sumEdge2Amount DESC, midId ASC
