UNWIND $VH_2_05 AS row
MATCH (g:Gene) WHERE id(g) = row[0]
MATCH (g)-[:DOWNREGULATES_DdG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
