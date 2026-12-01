UNWIND $VH_3_03 AS row
MATCH (g2:Gene) WHERE id(g2) = row[0]
MATCH (g2)-[:INTERACTS_GiG]-(g3:Gene)
MATCH (g3)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
