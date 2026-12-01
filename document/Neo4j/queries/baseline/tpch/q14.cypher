MATCH (l:Lineitem)-[:L_PART]->(p:Part)
USING SCAN l:Lineitem
WHERE l.shipdate >= date($date) AND l.shipdate < date($dateEnd)
RETURN 100.0 * sum(CASE WHEN p.type STARTS WITH 'PROMO' THEN l.extendedprice * (1.0 - l.discount) ELSE 0.0 END)
       / sum(l.extendedprice * (1.0 - l.discount)) AS promo_revenue
