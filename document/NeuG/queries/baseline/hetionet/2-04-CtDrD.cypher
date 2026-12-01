MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:RESEMBLES_DrD]-(d2:Disease)
RETURN count(*) AS count
