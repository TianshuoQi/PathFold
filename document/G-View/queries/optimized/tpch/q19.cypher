UNWIND $VQ19 AS row
MATCH (p:Part) WHERE id(p) = row[0]
WITH sum(CASE WHEN row[1] > 0.0 AND p.brand = $brand1
                   AND (p.container = 'SM CASE' OR p.container = 'SM BOX' OR p.container = 'SM PACK' OR p.container = 'SM PKG')
                   AND p.size >= 1 AND p.size <= 5 THEN row[1] END) AS revenue1,
     sum(CASE WHEN row[2] > 0.0 AND p.brand = $brand2
                   AND (p.container = 'MED BAG' OR p.container = 'MED BOX' OR p.container = 'MED PKG' OR p.container = 'MED PACK')
                   AND p.size >= 1 AND p.size <= 10 THEN row[2] END) AS revenue2,
     sum(CASE WHEN row[3] > 0.0 AND p.brand = $brand3
                   AND (p.container = 'LG CASE' OR p.container = 'LG BOX' OR p.container = 'LG PACK' OR p.container = 'LG PKG')
                   AND p.size >= 1 AND p.size <= 15 THEN row[3] END) AS revenue3
RETURN (CASE WHEN revenue1 IS NULL THEN 0.0 ELSE revenue1 END)
     + (CASE WHEN revenue2 IS NULL THEN 0.0 ELSE revenue2 END)
     + (CASE WHEN revenue3 IS NULL THEN 0.0 ELSE revenue3 END) AS revenue
