MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:DOWNREGULATES_DdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_DuG]-(d2:Disease)
RETURN count(*) AS count
