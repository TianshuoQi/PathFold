MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:EXPRESSES_AeG]-(a:Anatomy)
MATCH (a)-[:LOCALIZES_DlA]-(d:Disease)
RETURN count(*) AS count
