MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
