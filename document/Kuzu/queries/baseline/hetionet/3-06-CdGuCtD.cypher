MATCH (c1:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_CuG]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
