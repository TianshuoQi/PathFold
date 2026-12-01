MATCH (c1:Compound)-[:BINDS_CbG]-(g:Gene)
MATCH (g)-[:BINDS_CbG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
