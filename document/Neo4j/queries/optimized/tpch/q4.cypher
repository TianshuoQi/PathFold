MATCH (o:Orders) WHERE (((o.orderdate >= date($date)) AND (o.orderdate < date($dateEnd))) AND (o.tpchLateCnt > 0)) WITH o RETURN o.orderpriority AS o_orderpriority, count(*) AS order_count
ORDER BY o_orderpriority;
