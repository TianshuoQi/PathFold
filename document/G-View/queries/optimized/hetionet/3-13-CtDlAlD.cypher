UNWIND $VH_3_13 AS row
MATCH (a:Anatomy) WHERE id(a) = row[0]
MATCH (a)-[:LOCALIZES_DlA]-(d2:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
