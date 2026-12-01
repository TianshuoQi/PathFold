UNWIND $VH_2_01 AS row
MATCH (g:Gene) WHERE id(g) = row[0]
MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
