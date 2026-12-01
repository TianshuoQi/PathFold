MATCH (c:Customer)<-[:O_CUST]-(o:Orders)
WHERE c.mktsegment = $segment AND o.orderdate < date($date)
WITH DISTINCT o MATCH (o) WHERE (o.__neug_fill_state_n_rows_6037419fc44f63fa > 0) WITH o, CASE WHEN (max(o.tpchRevShippedAfter) IS NOT NULL) THEN max(o.tpchRevShippedAfter) ELSE toFloat(0) END AS revenue RETURN o.id AS l_orderkey, revenue, o.orderdate AS o_orderdate, o.shippriority AS o_shippriority
ORDER BY revenue DESC, o_orderdate
LIMIT 10
