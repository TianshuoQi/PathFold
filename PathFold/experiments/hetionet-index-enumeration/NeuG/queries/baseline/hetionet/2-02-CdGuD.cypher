MATCH (c:Compound)-[:DOWNREGULATES_CdG]-(g:Gene)
MATCH (g)-[:UPREGULATES_DuG]-(d:Disease)
RETURN count(*) AS count
