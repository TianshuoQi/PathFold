MATCH (c:Compound)-[:BINDS_CbG]-(g1:Gene)
MATCH (g1)-[:INTERACTS_GiG]-(g2:Gene)
MATCH (g2)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
