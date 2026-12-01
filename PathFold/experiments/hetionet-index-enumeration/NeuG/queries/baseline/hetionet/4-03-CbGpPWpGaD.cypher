MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:PARTICIPATES_GpPW]-(pw:Pathway)
MATCH (pw)-[:PARTICIPATES_GpPW]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
