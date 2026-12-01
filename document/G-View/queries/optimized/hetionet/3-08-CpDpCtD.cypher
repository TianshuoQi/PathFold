UNWIND $VH_3_08 AS row
MATCH (c2:Compound) WHERE id(c2) = row[0]
MATCH (c2)-[:TREATS_CtD]-(d2:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
