UNWIND $VH_2_04 AS row
MATCH (d1:Disease) WHERE id(d1) = row[0]
MATCH (d1)-[:RESEMBLES_DrD]-(d2:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
