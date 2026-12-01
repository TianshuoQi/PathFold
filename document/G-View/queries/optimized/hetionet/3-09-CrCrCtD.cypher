UNWIND $VH_3_09 AS row
MATCH (c3:Compound) WHERE id(c3) = row[0]
MATCH (c3)-[:TREATS_CtD]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
