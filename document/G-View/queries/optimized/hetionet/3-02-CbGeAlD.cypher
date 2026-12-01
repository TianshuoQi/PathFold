UNWIND $VH_3_02 AS row
MATCH (a:Anatomy) WHERE id(a) = row[0]
MATCH (a)-[:LOCALIZES_DlA]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
