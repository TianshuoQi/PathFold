UNWIND $VQ4 AS row
MATCH (o:Orders) WHERE id(o) = row[0]
  AND o.orderdate >= date($date) AND o.orderdate < date($dateEnd)
RETURN o.orderpriority AS o_orderpriority, count(*) AS order_count
ORDER BY o_orderpriority
