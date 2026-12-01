UNWIND $VH_3_07 AS row
MATCH (c2:Compound) WHERE id(c2) = row[0]
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
