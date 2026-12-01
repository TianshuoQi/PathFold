UNWIND $VQ14 AS row
WITH row WHERE row[1] > 0.0
MATCH (p:Part) WHERE id(p) = row[0]
WITH p.type AS p_type, row[1] AS revenue
RETURN 100.0 * sum(CASE WHEN p_type STARTS WITH 'PROMO' THEN revenue ELSE 0.0 END) / sum(revenue) AS promo_revenue
