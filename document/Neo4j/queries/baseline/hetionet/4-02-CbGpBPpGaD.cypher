MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:PARTICIPATES_GpBP]-(bp:BiologicalProcess)
MATCH (bp)-[:PARTICIPATES_GpBP]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
