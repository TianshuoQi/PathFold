UNWIND $VH_2_02 AS row
MATCH (g:Gene) WHERE id(g) = row[0]
MATCH (g)-[:UPREGULATES_DuG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
