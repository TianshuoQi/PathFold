MATCH (o:Orders) WHERE (((o.orderdate >= CAST($date AS DATE)) AND (o.orderdate < CAST($dateEnd AS DATE))) AND (o.tpchLateCnt > 0)) WITH o RETURN o.orderpriority AS o_orderpriority, count(*) AS order_count
ORDER BY o_orderpriority;
