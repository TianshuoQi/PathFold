UNWIND $VH_4_03 AS row
MATCH (pw:Pathway) WHERE id(pw) = row[0]
MATCH (pw)-[:PARTICIPATES_GpPW]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
