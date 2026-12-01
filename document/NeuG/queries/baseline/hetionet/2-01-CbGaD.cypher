MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
