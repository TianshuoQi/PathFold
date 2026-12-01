MATCH (c1:Compound)-[:RESEMBLES_CrC]-(c2:Compound)
MATCH (c2)-[:RESEMBLES_CrC]-(c3:Compound)
MATCH (c3)-[:TREATS_CtD]-(d:Disease)
RETURN count(*) AS count
