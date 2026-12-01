MATCH (o1:Orders)<-[:L_ORDER]-(l1:Lineitem)
WHERE l1.shipmode = $shipmode1 AND l1.commitdate < l1.receiptdate AND l1.shipdate < l1.commitdate
  AND l1.receiptdate >= CAST($date AS DATE) AND l1.receiptdate < CAST($dateEnd AS DATE)
WITH o1, count(*) AS lines1
WITH sum(CASE WHEN o1.orderpriority = '1-URGENT' OR o1.orderpriority = '2-HIGH' THEN lines1 ELSE 0 END) AS high1,
     sum(CASE WHEN o1.orderpriority <> '1-URGENT' AND o1.orderpriority <> '2-HIGH' THEN lines1 ELSE 0 END) AS low1
MATCH (o2:Orders)<-[:L_ORDER]-(l2:Lineitem)
WHERE l2.shipmode = $shipmode2 AND l2.commitdate < l2.receiptdate AND l2.shipdate < l2.commitdate
  AND l2.receiptdate >= CAST($date AS DATE) AND l2.receiptdate < CAST($dateEnd AS DATE)
WITH high1, low1, o2, count(*) AS lines2
WITH high1, low1, sum(CASE WHEN o2.orderpriority = '1-URGENT' OR o2.orderpriority = '2-HIGH' THEN lines2 ELSE 0 END) AS high2,
     sum(CASE WHEN o2.orderpriority <> '1-URGENT' AND o2.orderpriority <> '2-HIGH' THEN lines2 ELSE 0 END) AS low2
UNWIND [1, 2] AS k
RETURN CASE WHEN k = 1 THEN CAST($shipmode1 AS STRING) ELSE CAST($shipmode2 AS STRING) END AS l_shipmode,
       CASE WHEN k = 1 THEN high1 ELSE high2 END AS high_line_count,
       CASE WHEN k = 1 THEN low1 ELSE low2 END AS low_line_count
ORDER BY l_shipmode
