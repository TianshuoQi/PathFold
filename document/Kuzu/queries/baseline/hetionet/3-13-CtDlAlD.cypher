MATCH (c:Compound)-[:TREATS_CtD]-(d1:Disease)
MATCH (d1)-[:LOCALIZES_DlA]-(a:Anatomy)
MATCH (a)-[:LOCALIZES_DlA]-(d2:Disease)
RETURN count(*) AS count
