MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)
WHERE o.orderdate >= CAST($date AS DATE) AND o.orderdate < CAST($dateEnd AS DATE)
  AND l.commitdate < l.receiptdate
WITH o, count(*) AS late_lines
RETURN o.orderpriority AS o_orderpriority, count(*) AS order_count
ORDER BY o_orderpriority
