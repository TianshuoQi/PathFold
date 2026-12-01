MATCH (l:Lineitem)-[:L_SUPP]->(s:Supplier)
USING SCAN l:Lineitem
WHERE l.shipdate >= date($date) AND l.shipdate < date($dateEnd)
WITH s, sum(l.extendedprice * (1.0 - l.discount)) AS total_revenue
WITH collect({supplier: s, revenue: total_revenue}) AS revenues, max(total_revenue) AS max_rev
UNWIND revenues AS row
WITH row.supplier AS s2, row.revenue AS total_revenue, max_rev
WHERE total_revenue = max_rev
RETURN s2.id AS s_suppkey, s2.name AS s_name, s2.address AS s_address,
       s2.phone AS s_phone, total_revenue
ORDER BY s_suppkey
