UNWIND $VH_4_02 AS row
MATCH (bp:BiologicalProcess) WHERE id(bp) = row[0]
MATCH (bp)-[:PARTICIPATES_GpBP]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN coalesce(sum(row[1]), 0) AS count
