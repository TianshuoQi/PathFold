MATCH (c:Compound)-[:UPREGULATES_CuG]-(g:Gene)
MATCH (g)-[:DOWNREGULATES_DdG]-(d:Disease)
RETURN count(*) AS count
