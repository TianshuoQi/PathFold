MATCH (l1:Lineitem)-[:L_PART]->(p1:Part)
WHERE p1.brand = $brand1 AND (p1.container = 'SM CASE' OR p1.container = 'SM BOX' OR p1.container = 'SM PACK' OR p1.container = 'SM PKG') AND p1.size >= 1 AND p1.size <= 5
  AND (l1.shipmode = 'AIR' OR l1.shipmode = 'AIR REG') AND l1.shipinstruct = 'DELIVER IN PERSON'
  AND l1.quantity >= CAST($quantity1 AS DOUBLE) AND l1.quantity <= CAST($quantity1 AS DOUBLE) + 10.0
WITH p1, sum(l1.extendedprice * (1.0 - l1.discount)) AS part_revenue1
WITH sum(part_revenue1) AS revenue1
MATCH (l2:Lineitem)-[:L_PART]->(p2:Part)
WHERE p2.brand = $brand2 AND (p2.container = 'MED BAG' OR p2.container = 'MED BOX' OR p2.container = 'MED PKG' OR p2.container = 'MED PACK') AND p2.size >= 1 AND p2.size <= 10
  AND (l2.shipmode = 'AIR' OR l2.shipmode = 'AIR REG') AND l2.shipinstruct = 'DELIVER IN PERSON'
  AND l2.quantity >= CAST($quantity2 AS DOUBLE) AND l2.quantity <= CAST($quantity2 AS DOUBLE) + 10.0
WITH revenue1, p2, sum(l2.extendedprice * (1.0 - l2.discount)) AS part_revenue2
WITH revenue1, sum(part_revenue2) AS revenue2
MATCH (l3:Lineitem)-[:L_PART]->(p3:Part)
WHERE p3.brand = $brand3 AND (p3.container = 'LG CASE' OR p3.container = 'LG BOX' OR p3.container = 'LG PACK' OR p3.container = 'LG PKG') AND p3.size >= 1 AND p3.size <= 15
  AND (l3.shipmode = 'AIR' OR l3.shipmode = 'AIR REG') AND l3.shipinstruct = 'DELIVER IN PERSON'
  AND l3.quantity >= CAST($quantity3 AS DOUBLE) AND l3.quantity <= CAST($quantity3 AS DOUBLE) + 10.0
WITH revenue1, revenue2, p3, sum(l3.extendedprice * (1.0 - l3.discount)) AS part_revenue3
WITH revenue1, revenue2, sum(part_revenue3) AS revenue3
RETURN (CASE WHEN revenue1 IS NULL THEN 0.0 ELSE revenue1 END)
     + (CASE WHEN revenue2 IS NULL THEN 0.0 ELSE revenue2 END)
     + (CASE WHEN revenue3 IS NULL THEN 0.0 ELSE revenue3 END) AS revenue
