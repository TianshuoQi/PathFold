MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:PRESENTS_DpS]-(s:Symptom)
MATCH (s)-[:PRESENTS_DpS]-(d2:Disease)
RETURN count(*) AS count
