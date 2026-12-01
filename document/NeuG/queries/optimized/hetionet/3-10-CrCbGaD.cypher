MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease)
RETURN count(*) AS count
