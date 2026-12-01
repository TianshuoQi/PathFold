MATCH (l:Lineitem)-[:L_PART]->(p:Part)
WHERE l.shipdate >= CAST($date AS DATE) AND l.shipdate < CAST($dateEnd AS DATE)
WITH p, sum(l.extendedprice * (1.0 - l.discount)) AS revenue
WITH p.type AS p_type, revenue
RETURN 100.0 * sum(CASE WHEN p_type STARTS WITH 'PROMO' THEN revenue ELSE 0.0 END) / sum(revenue) AS promo_revenue
