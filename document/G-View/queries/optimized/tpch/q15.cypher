UNWIND $VQ15 AS row
WITH row WHERE row[1] > 0.0
WITH max(row[1]) AS max_rev
UNWIND $VQ15 AS row
WITH max_rev, row WHERE row[1] > 0.0 AND row[1] = max_rev
MATCH (s2:Supplier) WHERE id(s2) = row[0]
RETURN s2.id AS s_suppkey, s2.name AS s_name, s2.address AS s_address,
       s2.phone AS s_phone, row[1] AS total_revenue
ORDER BY s_suppkey
