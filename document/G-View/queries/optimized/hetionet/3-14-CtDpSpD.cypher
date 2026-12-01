UNWIND $VH_3_14 AS row
MATCH (s:Symptom) WHERE id(s) = row[0]
MATCH (s)-[:PRESENTS_DpS]-(d2:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
