UNWIND $VQ12A AS row
MATCH (o1:Orders) WHERE id(o1) = row[0]
WITH o1, row[1] AS lines1
WITH sum(CASE WHEN o1.orderpriority = '1-URGENT' OR o1.orderpriority = '2-HIGH' THEN lines1 ELSE 0 END) AS high1,
     sum(CASE WHEN o1.orderpriority <> '1-URGENT' AND o1.orderpriority <> '2-HIGH' THEN lines1 ELSE 0 END) AS low1
UNWIND $VQ12B AS row
MATCH (o2:Orders) WHERE id(o2) = row[0]
WITH high1, low1, o2, row[1] AS lines2
WITH high1, low1, sum(CASE WHEN o2.orderpriority = '1-URGENT' OR o2.orderpriority = '2-HIGH' THEN lines2 ELSE 0 END) AS high2,
     sum(CASE WHEN o2.orderpriority <> '1-URGENT' AND o2.orderpriority <> '2-HIGH' THEN lines2 ELSE 0 END) AS low2
UNWIND [1, 2] AS k
RETURN CASE WHEN k = 1 THEN $shipmode1 ELSE $shipmode2 END AS l_shipmode,
       CASE WHEN k = 1 THEN high1 ELSE high2 END AS high_line_count,
       CASE WHEN k = 1 THEN low1 ELSE low2 END AS low_line_count
ORDER BY l_shipmode
