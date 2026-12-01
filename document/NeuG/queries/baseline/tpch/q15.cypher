MATCH (l:Lineitem)-[:L_SUPP]->(s:Supplier)
WHERE l.shipdate >= CAST($date AS DATE) AND l.shipdate < CAST($dateEnd AS DATE)
WITH s, sum(l.extendedprice * (1.0 - l.discount)) AS rev
WITH max(rev) AS max_rev
MATCH (l2:Lineitem)-[:L_SUPP]->(s2:Supplier)
WHERE l2.shipdate >= CAST($date AS DATE) AND l2.shipdate < CAST($dateEnd AS DATE)
WITH s2, max_rev, sum(l2.extendedprice * (1.0 - l2.discount)) AS total_revenue
WHERE total_revenue = max_rev
RETURN s2.id AS s_suppkey, s2.name AS s_name, s2.address AS s_address,
       s2.phone AS s_phone, total_revenue
ORDER BY s_suppkey
